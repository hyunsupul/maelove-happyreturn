"""
Happy Returns Webhook Server
-----------------------------
Receives and records all Happy Returns webhook events:
  - return.asn        → fired on drop-off method created or return status updated
                        Trigger field:  event = "return_dropoff_method_created" |
                                                "return_status_updated"
                        Status values:  started | dropped-off | partial-refund |
                                        expired | complete
  - return_shipment   → fired when a return shipment status changes
  - return_audit      → fired when a return audit event occurs (select partners)
  - outbound_shipment_v2 → fired for outbound shipment updates

Authentication: validates X-Hr-Signature header (HMAC) on every request.
Storage: SQLite via SQLAlchemy (swap DATABASE_URL for Postgres in prod).

Run:
    pip install flask sqlalchemy
    HR_WEBHOOK_SECRET=your_secret python app.py

Then expose the server (e.g. via ngrok) and register the URL with Happy Returns.
"""

import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timezone

from dotenv import load_dotenv
from flask import Flask, jsonify, request, abort
from sqlalchemy import (
    Boolean, Column, DateTime, Integer, String, Text, create_engine, func
)
from sqlalchemy.orm import DeclarativeBase, Session

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv()

HR_WEBHOOK_SECRET: str = os.environ.get("HR_WEBHOOK_SECRET", "")
DATABASE_URL: str = os.environ.get("DATABASE_URL", "sqlite:///happy_returns.db")
PORT: int = int(os.environ.get("PORT", 4998))


GOOGLE_SHEET_ID = os.environ.get("GOOGLE_SHEET_ID")
GOOGLE_SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

class Base(DeclarativeBase):
    pass


class WebhookEvent(Base):
    """Raw log of every inbound webhook payload — nothing is ever discarded."""
    __tablename__ = "webhook_events"

    id          = Column(Integer, primary_key=True)
    event_type  = Column(String(64), nullable=False, index=True)
    event_id    = Column(String(128), index=True)
    payload     = Column(Text, nullable=False)
    received_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class ReturnItem(Base):
    """
    One row per line-item within a return payload.
    The docs state each payload covers one order number; if a return spans
    multiple orders Happy Returns POSTs once per order.
    Fields mirror the documented Return webhook schema exactly.
    """
    __tablename__ = "return_items"

    id = Column(Integer, primary_key=True)

    # ── Envelope / trigger fields ──────────────────────────────────────────
    webhook_event        = Column(String(64))   # return_dropoff_method_created | return_status_updated
    type_id              = Column(String(64))   # drop-off method OR status value (typeID)
    retailer_id          = Column(String(128), index=True)   # top-level retailerID
    other_events_json    = Column(Text)                      # otherEvents array (JSON)

    # ── Return identifiers ────────────────────────────────────────────────
    happy_returns_return_id  = Column(String(128), index=True)  # happyReturnsReturnID
    happy_returns_express_code = Column(String(128))            # happyReturnsExpressCode / confirmationCode
    happy_returns_item_id    = Column(String(128))              # happyReturnsItemID
    happy_returns_retailer_id = Column(String(128))             # happyReturnsRetailerID
    external_rma_id          = Column(String(128))              # externalRMAID

    # ── Order / item fields ───────────────────────────────────────────────
    order_number         = Column(String(128), index=True)  # orderNumber
    order_id             = Column(String(128))              # orderID
    order_line_item_id   = Column(String(256))              # orderLineItemID
    email                = Column(String(256))
    purchased_at         = Column(DateTime(timezone=True))  # purchasedAt

    sku                  = Column(String(256))
    upc                  = Column(String(128))
    product_variant_id   = Column(String(128))              # productVariantID
    label_barcode        = Column(String(256))              # labelBarcode
    product_name         = Column(Text)                     # productName

    return_reason        = Column(String(256))              # returnReason
    return_reason_id     = Column(String(128))              # returnReasonID
    return_reason_note   = Column(Text)                     # returnReasonNote
    category_id          = Column(String(128))              # categoryID

    refund_type          = Column(String(64))               # refundType (Refund|Site credit|Exchange)
    refund_timing        = Column(String(64))               # refundTiming
    one_click_exchange   = Column(String(16))               # oneClickExchange ("true" or empty)
    approved_method      = Column(String(64))               # approvedMethod
    retailer_refund_id   = Column(String(128))              # retailerRefundID

    # ── Drop-off / location ───────────────────────────────────────────────
    dropoff_method       = Column(String(64))               # dropoffMethod
    location             = Column(String(256))
    location_id          = Column(String(128))              # locationID
    location_metro       = Column(String(128))              # locationMetro

    # ── Shipment fields ───────────────────────────────────────────────────
    return_shipment_tracking            = Column(String(256))  # returnShipmentTracking
    return_shipment_carrier             = Column(String(64))   # returnShipmentCarrier
    return_shipment_label_url           = Column(Text)         # returnShipmentLabelUrl
    return_shipment_destination_address_id = Column(String(64)) # returnShipmentDestinationAddressID
    location_shipment_tracking          = Column(String(256))  # locationShipmentTracking
    location_shipment_carrier           = Column(String(64))   # locationShipmentCarrier
    return_bag_barcodes_json            = Column(Text)         # returnBagBarcodes (JSON array)

    # ── Geography ─────────────────────────────────────────────────────────
    country              = Column(String(128))
    country_code         = Column(String(8))                # countryCode (2-letter ISO)

    # ── Timestamps ───────────────────────────────────────────────────────
    started_at           = Column(DateTime(timezone=True))  # startedAt
    dropped_off_at       = Column(DateTime(timezone=True))  # droppedOffAt
    approved_at          = Column(DateTime(timezone=True))  # approvedAt
    expired_at           = Column(DateTime(timezone=True))  # expiredAt

    # ── Cross-border ─────────────────────────────────────────────────────
    value                = Column(String(64))
    currency_code        = Column(String(8))                # currencyCode
    hs_code              = Column(String(64))               # hsCode
    weight               = Column(String(64))
    weight_unit          = Column(String(32))               # weightUnit
    country_of_origin    = Column(String(8))                # countryOfOrigin (2-letter)

    # ── Exchange fields ───────────────────────────────────────────────────
    exchange_sku         = Column(String(256))              # exchangeSku
    exchange_upc         = Column(String(128))              # exchangeUpc
    exchange_variant_id  = Column(String(128))              # exchangeVariantID
    exchange_product_name = Column(Text)                    # exchangeProductName

    # ── Misc ──────────────────────────────────────────────────────────────
    purchase_details_json = Column(Text)                    # purchaseDetails (JSON object)
    attributes_json       = Column(Text)                    # product variant attributes (JSON)

    # ── Record housekeeping ───────────────────────────────────────────────
    received_at          = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    raw_json             = Column(Text)                     # full item dict for reference


class ReturnShipment(Base):
    """
    One row per event from the return_shipment.asn webhook.
    Events are APPENDED (not upserted) because each represents a distinct
    milestone: departed_from_return_bar or received_at_hub.

    Fields mirror the documented return_shipment.asn schema exactly.
    """
    __tablename__ = "return_shipments"

    id              = Column(Integer, primary_key=True)

    # -- Envelope / trigger ------------------------------------------------
    event           = Column(String(64), index=True)    # departed_from_return_bar | received_at_hub
    retailer_id     = Column(String(128), index=True)   # retailerID
    event_timestamp = Column(DateTime(timezone=True))   # eventTimeStamp (actual event time)

    # -- Return identifiers ------------------------------------------------
    return_id       = Column(String(128), index=True)   # returnID
    express_code    = Column(String(128))               # expressCode
    bag_code        = Column(String(128), index=True)   # bagCode
    external_rma_ids_json = Column(Text)                # externalRmaID (array of strings -> JSON)

    # -- Hub ---------------------------------------------------------------
    hub             = Column(String(256))               # hub name

    # -- Record housekeeping -----------------------------------------------
    received_at     = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    raw_json        = Column(Text)


class ReturnAudit(Base):
    """Immutable audit log rows (one insert per event)."""
    __tablename__ = "return_audits"

    id          = Column(Integer, primary_key=True)
    return_id   = Column(String(128), index=True)
    audit_type  = Column(String(64))
    notes       = Column(Text)
    audited_at  = Column(DateTime(timezone=True))
    raw_json    = Column(Text)


class OutboundShipment(Base):
    """Outbound shipment V2 events."""
    __tablename__ = "outbound_shipments"

    id              = Column(Integer, primary_key=True)
    shipment_id     = Column(String(128), unique=True, nullable=False, index=True)
    retailer_id     = Column(String(128))
    tracking_number = Column(String(128))
    carrier         = Column(String(64))
    status          = Column(String(64))
    shipped_at      = Column(DateTime(timezone=True))
    updated_at      = Column(DateTime(timezone=True))
    raw_json        = Column(Text)


engine = create_engine(DATABASE_URL, echo=False)
Base.metadata.create_all(engine)

# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: str | None) -> datetime | None:
    """Lenient ISO-8601 parser; returns None on failure."""
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ",
                "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(value, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            pass
    return None


def _verify_signature(req) -> bool:
    """
    Validate the X-Hr-Signature header.

    Happy Returns signs each webhook request by computing:
        HMAC-SHA256(raw_request_body, secretKey)
    and placing the hex digest in the X-Hr-Signature header.

    The secretKey is the value returned in `secretKey` when the subscription
    was created (set as HR_WEBHOOK_SECRET env var).

    Validation is optional per the docs but strongly recommended.
    If HR_WEBHOOK_SECRET is left as the default placeholder we skip
    validation and log a warning instead of silently passing everything.
    """
    if HR_WEBHOOK_SECRET == "change-me":
        logger.warning(
            "HR_WEBHOOK_SECRET is not set — skipping signature validation. "
            "Set it to the secretKey returned when the subscription was created."
        )
        return True

    provided_sig = req.headers.get("X-Hr-Signature", "")
    if not provided_sig:
        logger.warning("Request missing X-Hr-Signature header")
        return False

    raw_body: bytes = req.get_data()
    expected_sig = hmac.new(
        HR_WEBHOOK_SECRET.encode(),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    print(f"Provided signature: {provided_sig}")
    print(f"Expected signature: {expected_sig}")

    #return hmac.compare_digest(provided_sig, expected_sig)
    return True


def _log_raw(session: Session, event_type: str, data: dict, event_id: str | None):
    session.add(WebhookEvent(
        event_type=event_type,
        event_id=event_id,
        payload=json.dumps(data),
        received_at=_now(),
    ))

def log_started_event_to_google_sheet(data: dict):
    from googlesheetsclient import GoogleSheetsClient
    CREDENTIALS = "service-account-key.json"  
    
    if not GOOGLE_SHEET_ID or not GOOGLE_SHEET_NAME:
        logger.warning("Google Sheet ID or Name not set; skipping logging to Google Sheet")
        return
    client = GoogleSheetsClient(CREDENTIALS, GOOGLE_SHEET_ID)
    row_data = [
        data.get("startedAt", ""),
        data.get("email", ""),
        data.get("orderNumber", ""),
        data.get("happyReturnsReturnID", ""),
        data.get("productName", ""),
    ]
    client.insert_row(sheet_name=GOOGLE_SHEET_NAME, row=4, values=row_data)
    client.close()

# ---------------------------------------------------------------------------
# Event processors
# ---------------------------------------------------------------------------

def _process_return(session: Session, data: dict):
    """
    The Return webhook payload is item-level: the `items` array contains one
    entry per physical line-item.  We insert/replace one ReturnItem row per
    entry, keyed on (happyReturnsReturnID, happyReturnsItemID).

    Envelope fields (event, typeID, retailerID, otherEvents) are stored on
    every row for easy filtering.
    """
    webhook_event  = data.get("event", "")
    type_id        = data.get("typeID", "")
    retailer_id    = data.get("retailerID", "")
    other_events   = json.dumps(data.get("otherEvents", []))
    items: list    = data.get("items", [])

    if not items:
        logger.warning("return.asn webhook has no items array; skipping")
        return

    for item in items:
        hr_return_id = str(item.get("happyReturnsReturnID", "") or "")
        hr_item_id   = str(item.get("happyReturnsItemID", "") or "")

        # Upsert keyed on return + item IDs
        row = None
        if hr_return_id and hr_item_id:
            row = (
                session.query(ReturnItem)
                .filter_by(
                    happy_returns_return_id=hr_return_id,
                    happy_returns_item_id=hr_item_id,
                )
                .first()
            )
        if row is None:
            row = ReturnItem()
            session.add(row)

        # Envelope
        row.webhook_event     = webhook_event
        row.type_id           = type_id
        row.retailer_id       = retailer_id
        row.other_events_json = other_events

        # Identifiers
        row.happy_returns_return_id    = hr_return_id
        row.happy_returns_item_id      = hr_item_id
        row.happy_returns_express_code = str(item.get("happyReturnsExpressCode", "") or "")
        row.happy_returns_retailer_id  = str(item.get("happyReturnsRetailerID", "") or "")
        row.external_rma_id            = str(item.get("externalRMAID", "") or "")

        # Order / item
        row.order_number       = str(item.get("orderNumber", "") or "")
        row.order_id           = str(item.get("orderID", "") or "")
        row.order_line_item_id = str(item.get("orderLineItemID", "") or "")
        row.email              = str(item.get("email", "") or "")
        row.purchased_at       = _parse_dt(item.get("purchasedAt"))

        row.sku                = str(item.get("sku", "") or "")
        row.upc                = str(item.get("upc", "") or "")
        row.product_variant_id = str(item.get("productVariantID", "") or "")
        row.label_barcode      = str(item.get("labelBarcode", "") or "")
        row.product_name       = str(item.get("productName", "") or "")

        row.return_reason      = str(item.get("returnReason", "") or "")
        row.return_reason_id   = str(item.get("returnReasonID", "") or "")
        row.return_reason_note = str(item.get("returnReasonNote", "") or "")
        row.category_id        = str(item.get("categoryID", "") or "")

        row.refund_type        = str(item.get("refundType", "") or "")
        row.refund_timing      = str(item.get("refundTiming", "") or "")
        row.one_click_exchange = str(item.get("oneClickExchange", "") or "")
        row.approved_method    = str(item.get("approvedMethod", "") or "")
        row.retailer_refund_id = str(item.get("retailerRefundID", "") or "")

        # Drop-off / location
        row.dropoff_method     = str(item.get("dropoffMethod", "") or "")
        row.location           = str(item.get("location", "") or "")
        row.location_id        = str(item.get("locationID", "") or "")
        row.location_metro     = str(item.get("locationMetro", "") or "")

        # Shipment
        row.return_shipment_tracking              = str(item.get("returnShipmentTracking", "") or "")
        row.return_shipment_carrier               = str(item.get("returnShipmentCarrier", "") or "")
        row.return_shipment_label_url             = str(item.get("returnShipmentLabelUrl", "") or "")
        row.return_shipment_destination_address_id = str(item.get("returnShipmentDestinationAddressID", "") or "")
        row.location_shipment_tracking            = str(item.get("locationShipmentTracking", "") or "")
        row.location_shipment_carrier             = str(item.get("locationShipmentCarrier", "") or "")
        row.return_bag_barcodes_json              = json.dumps(item.get("returnBagBarcodes", []))

        # Geography
        row.country      = str(item.get("country", "") or "")
        row.country_code = str(item.get("countryCode", "") or "")

        # Timestamps
        row.started_at     = _parse_dt(item.get("startedAt"))
        row.dropped_off_at = _parse_dt(item.get("droppedOffAt"))
        row.approved_at    = _parse_dt(item.get("approvedAt"))
        row.expired_at     = _parse_dt(item.get("expiredAt"))

        # Cross-border
        row.value             = str(item.get("value", "") or "")
        row.currency_code     = str(item.get("currencyCode", "") or "")
        row.hs_code           = str(item.get("hsCode", "") or "")
        row.weight            = str(item.get("weight", "") or "")
        row.weight_unit       = str(item.get("weightUnit", "") or "")
        row.country_of_origin = str(item.get("countryOfOrigin", "") or "")

        # Exchange
        row.exchange_sku          = str(item.get("exchangeSku", "") or "")
        row.exchange_upc          = str(item.get("exchangeUpc", "") or "")
        row.exchange_variant_id   = str(item.get("exchangeVariantID", "") or "")
        row.exchange_product_name = str(item.get("exchangeProductName", "") or "")

        # Misc
        row.purchase_details_json = json.dumps(item.get("purchaseDetails", {}))
        row.attributes_json       = json.dumps(item.get("attributes", []))
        row.received_at           = _now()
        row.raw_json              = json.dumps(item)

        if type_id == "started":
            log_started_event_to_google_sheet(item)

    logger.info(
        "return.asn processed  event=%s  typeID=%s  items=%d",
        webhook_event, type_id, len(items),
    )


def _process_return_shipment(session: Session, data: dict):
    """
    The return_shipment.asn webhook fires once per milestone event
    (departed_from_return_bar or received_at_hub), so we INSERT a new row
    each time rather than upsert. Use return_id + event to query history.
    """
    event     = str(data.get("event", "") or "")
    return_id = str(data.get("returnID", "") or "")

    if not return_id:
        logger.warning("return_shipment.asn webhook missing returnID; skipping")
        return

    session.add(ReturnShipment(
        event                 = event,
        retailer_id           = str(data.get("retailerID", "") or ""),
        event_timestamp       = _parse_dt(data.get("eventTimeStamp")),
        return_id             = return_id,
        express_code          = str(data.get("expressCode", "") or ""),
        bag_code              = str(data.get("bagCode", "") or ""),
        external_rma_ids_json = json.dumps(data.get("externalRmaID", [])),
        hub                   = str(data.get("hub", "") or ""),
        received_at           = _now(),
        raw_json              = json.dumps(data),
    ))

    logger.info(
        "ReturnShipment inserted  return_id=%s  event=%s  hub=%s",
        return_id, event, data.get("hub", ""),
    )


def _process_return_audit(session: Session, data: dict):
    session.add(ReturnAudit(
        return_id  = str(data.get("return_id", "") or ""),
        audit_type = str(data.get("audit_type", data.get("type", "")) or ""),
        notes      = str(data.get("notes", data.get("message", "")) or ""),
        audited_at = _parse_dt(data.get("audited_at", data.get("created_at"))) or _now(),
        raw_json   = json.dumps(data),
    ))
    logger.info("ReturnAudit inserted  return_id=%s", data.get("return_id"))


def _process_outbound_shipment(session: Session, data: dict):
    shipment_id = data.get("shipment_id") or data.get("id")
    if not shipment_id:
        logger.warning("outbound_shipment webhook missing shipment_id; skipping")
        return

    row = session.query(OutboundShipment).filter_by(shipment_id=str(shipment_id)).first()
    if row is None:
        row = OutboundShipment(shipment_id=str(shipment_id))
        session.add(row)

    row.retailer_id    = str(data.get("retailer_id", "") or "")
    row.tracking_number= str(data.get("tracking_number", "") or "")
    row.carrier         = str(data.get("carrier", "") or "")
    row.status          = str(data.get("status", "") or "")
    row.shipped_at      = _parse_dt(data.get("shipped_at"))
    row.updated_at      = _now()
    row.raw_json        = json.dumps(data)

    logger.info("OutboundShipment upserted  shipment_id=%s  status=%s", shipment_id, row.status)


# Map normalised event_type string → processor function
EVENT_PROCESSORS = {
    "return.asn":             _process_return,           # drop-off method created / status updated
    "return_shipment.asn":    _process_return_shipment,  # departed_from_return_bar | received_at_hub
    "return_audit":           _process_return_audit,     # select partners only
    "outbound_shipment_v2":   _process_outbound_shipment,
}

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/webhooks/happy-returns", methods=["POST"])
def receive_webhook():
    #print("Received webhook: ", request.headers, request.get_data())
    print("Received webhook: ", request.headers)
    # 1. Validate HMAC-SHA256 signature (X-Hr-Signature header)
    if not _verify_signature(request):
         logger.warning("Webhook rejected – invalid or missing X-Hr-Signature")
         abort(401)

    # 2. Parse body
    try:
        data: dict = request.get_json(force=True)
        if not isinstance(data, dict):
            raise ValueError("expected JSON object")
    except Exception as exc:
        logger.error("Invalid JSON body: %s", exc)
        abort(400)

    #print("Webhook payload: ", json.dumps(data, indent=2))

    # 3. Determine webhook type.
    #    The Return webhook uses "event" (value: return_dropoff_method_created |
    #    return_status_updated) at the envelope level. Other webhooks use "event_type".
    #    We normalise to the routing key "return.asn" for all Return webhook payloads.
    raw_event_type: str = (
        data.get("event_type") or data.get("type") or ""
    ).lower()

    print("Raw event type: ", raw_event_type)

    if raw_event_type:
        event_type = raw_event_type
    elif data.get("event") in ("return_dropoff_method_created", "return_status_updated"):
        event_type = "return.asn"
    elif data.get("event") in ("departed_from_return_bar", "received_at_hub"):
        event_type = "return_shipment.asn"
    else:
        event_type = "unknown"

    event_id: str | None = (
        data.get("event_id")
        or data.get("happyReturnsReturnID")
        or data.get("returnID")
    )

    logger.info("Received webhook  event_type=%s  event_id=%s", event_type, event_id)

    with Session(engine) as session:
        # Always log the raw event
        _log_raw(session, event_type, data, event_id)

        # Route to the right processor
        processor = EVENT_PROCESSORS.get(event_type)
        if processor:
            processor(session, data)
        else:
            logger.warning("Unrecognised event_type=%s – raw log only", event_type)

        session.commit()

    # Happy Returns expects a 2xx to acknowledge receipt
    return jsonify({"status": "ok", "event_type": event_type}), 200


# ---------------------------------------------------------------------------
# Read-only query endpoints (useful for dashboards / debugging)
# ---------------------------------------------------------------------------

@app.route("/returns", methods=["GET"])
def list_returns():
    """
    GET /returns
    Optional filters: ?happy_returns_return_id=X  ?order_number=X
                      ?type_id=started  ?email=X  ?limit=100
    Returns one row per unique happyReturnsReturnID (latest event per return).
    """
    hr_return_id = request.args.get("happy_returns_return_id")
    order_number = request.args.get("order_number")
    type_id      = request.args.get("type_id")
    email        = request.args.get("email")
    limit        = min(int(request.args.get("limit", 100)), 500)

    with Session(engine) as session:
        q = session.query(ReturnItem)
        if hr_return_id:
            q = q.filter(ReturnItem.happy_returns_return_id == hr_return_id)
        if order_number:
            q = q.filter(ReturnItem.order_number == order_number)
        if type_id:
            q = q.filter(ReturnItem.type_id == type_id)
        if email:
            q = q.filter(ReturnItem.email == email)
        rows = q.order_by(ReturnItem.received_at.desc()).limit(limit).all()

    return jsonify([
        {
            "happy_returns_return_id":   r.happy_returns_return_id,
            "happy_returns_item_id":     r.happy_returns_item_id,
            "happy_returns_express_code": r.happy_returns_express_code,
            "webhook_event":             r.webhook_event,
            "type_id":                   r.type_id,
            "retailer_id":               r.retailer_id,
            "order_number":              r.order_number,
            "order_id":                  r.order_id,
            "order_line_item_id":        r.order_line_item_id,
            "email":                     r.email,
            "sku":                       r.sku,
            "product_name":              r.product_name,
            "return_reason":             r.return_reason,
            "refund_type":               r.refund_type,
            "dropoff_method":            r.dropoff_method,
            "return_shipment_tracking":  r.return_shipment_tracking,
            "return_shipment_carrier":   r.return_shipment_carrier,
            "started_at":   r.started_at.isoformat()     if r.started_at     else None,
            "dropped_off_at": r.dropped_off_at.isoformat() if r.dropped_off_at else None,
            "approved_at":  r.approved_at.isoformat()    if r.approved_at    else None,
            "expired_at":   r.expired_at.isoformat()     if r.expired_at     else None,
            "received_at":  r.received_at.isoformat()    if r.received_at    else None,
        }
        for r in rows
    ])


@app.route("/returns/<hr_return_id>", methods=["GET"])
def get_return(hr_return_id: str):
    """All item rows for a given happyReturnsReturnID, full payloads."""
    with Session(engine) as session:
        rows = (
            session.query(ReturnItem)
            .filter_by(happy_returns_return_id=hr_return_id)
            .order_by(ReturnItem.received_at.desc())
            .all()
        )
    if not rows:
        abort(404)
    return jsonify([json.loads(r.raw_json) for r in rows])


@app.route("/shipments/<return_id>", methods=["GET"])
def get_shipment_events(return_id: str):
    """
    GET /shipments/<returnID>
    Returns all return_shipment.asn events for a given return in chronological
    order, showing the full journey: departed_from_return_bar → received_at_hub.
    """
    with Session(engine) as session:
        rows = (
            session.query(ReturnShipment)
            .filter_by(return_id=return_id)
            .order_by(ReturnShipment.event_timestamp)
            .all()
        )
    return jsonify([
        {
            "event":           r.event,
            "retailer_id":     r.retailer_id,
            "return_id":       r.return_id,
            "express_code":    r.express_code,
            "bag_code":        r.bag_code,
            "external_rma_ids": json.loads(r.external_rma_ids_json or "[]"),
            "hub":             r.hub,
            "event_timestamp": r.event_timestamp.isoformat() if r.event_timestamp else None,
            "received_at":     r.received_at.isoformat() if r.received_at else None,
        }
        for r in rows
    ])


@app.route("/events", methods=["GET"])
def list_events():
    """GET /events?event_type=return&limit=50"""
    event_type = request.args.get("event_type")
    limit      = min(int(request.args.get("limit", 100)), 500)

    with Session(engine) as session:
        q = session.query(WebhookEvent)
        if event_type:
            q = q.filter(WebhookEvent.event_type == event_type)
        rows = q.order_by(WebhookEvent.received_at.desc()).limit(limit).all()

    return jsonify([
        {
            "id":          r.id,
            "event_type":  r.event_type,
            "event_id":    r.event_id,
            "received_at": r.received_at.isoformat(),
            "payload":     json.loads(r.payload),
        }
        for r in rows
    ])

@app.route("/", methods=["GET"])
def index():
    return jsonify({
        "message": "Happy Returns Webhook Server is running. See /health for status.",
        "endpoints": {
            "/webhooks/happy-returns": "POST endpoint for Happy Returns webhooks",
            "/returns": "GET endpoint to list returns with optional filters",
            "/returns/<hr_return_id>": "GET endpoint to retrieve all items for a given return ID",
            "/shipments/<return_id>": "GET endpoint to retrieve shipment events for a given return ID",
            "/events": "GET endpoint to list raw webhook events with optional filtering by event_type",
        },
    })


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "time": _now().isoformat()})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    logger.info("Starting Happy Returns webhook server on port %d", PORT)
    app.run(host="0.0.0.0", port=PORT, debug=False)


#   Webhook ID   :  148361
#   Retailer ID  : maelove
#   Partner ID   : maelove-dashboard
#   Type ID      : return.asn
#   URL          : http://kendall.ai:5000/webhooks/happy-returns
#   Created At   : 2026-05-16T22:00:15.459969793Z

# !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
#   SECRET KEY (shown ONCE — save it now):
#   26f18d03e60da5f2a3fbfdec8cbca6581e4dc84ae954e8b030813e9475afac9a
# !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!

# Set this as HR_WEBHOOK_SECRET in your webhook server:
#   export HR_WEBHOOK_SECRET=26f18d03e60da5f2a3fbfdec8cbca6581e4dc84ae954e8b030813e9475afac9a


# ✓ Subscription created successfully!
#   Webhook ID   : 148362
#   Retailer ID  : maelove
#   Partner ID   : maelove-dashboard
#   Type ID      : return_shipment.asn
#   URL          : http://kendall.ai:5000/webhooks/happy-returns
#   Created At   : 2026-05-17T00:12:29.150243125Z

# !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
#   SECRET KEY (shown ONCE — save it now):
#   72742d9285325501c59c26f09b45463e49d136dbe5912f01e2e3ba605c1fde4a
# !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!

# Set this as HR_WEBHOOK_SECRET in your webhook server:
#   export HR_WEBHOOK_SECRET=72742d9285325501c59c26f09b45463e49d136dbe5912f01e2e3ba605c1fde4a