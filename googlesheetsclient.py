"""
Google Sheets Client
====================
A Python class for interacting with Google Sheets via the Google Sheets API v4.

Requirements:
    pip install google-auth google-auth-oauthlib google-auth-httplib2 google-api-python-client

Authentication setup:
    1. Go to https://console.cloud.google.com/
    2. Create a project and enable the Google Sheets API
    3. Create a Service Account and download the JSON credentials file
       (or use OAuth2 for user-based auth)
    4. Share your spreadsheet with the service account email
"""

from __future__ import annotations

import json
import time
from typing import Any

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from datetime import datetime, timedelta


SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


class GoogleSheetsClient:
    """
    A client for reading and writing Google Sheets.

    Parameters
    ----------
    credentials_path : str
        Path to a service account JSON key file.
    spreadsheet_id : str
        The ID of the Google Spreadsheet to work with (from the URL).

    Examples
    --------
    >>> client = GoogleSheetsClient("service_account.json", "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms")
    >>> client.update_cell("Sheet1", 1, 1, "Hello, world!")
    >>> new_sheet = client.create_sheet("My New Sheet")
    >>> client.copy_sheet(0, "Copied Sheet")
    """

    def __init__(self, credentials_path: str, spreadsheet_id: str) -> None:
        self.spreadsheet_id = spreadsheet_id
        self._service = self._build_service(credentials_path)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _build_service(self, credentials_path: str):
        """Authenticate and return a Sheets API service object."""
        credentials = service_account.Credentials.from_service_account_file(
            credentials_path, scopes=SCOPES
        )
        return build("sheets", "v4", credentials=credentials)

    @property
    def _sheets(self):
        return self._service.spreadsheets()

    def _col_letter(self, col: int) -> str:
        """Convert a 1-based column index to a letter (e.g. 1 → A, 27 → AA)."""
        result = ""
        while col > 0:
            col, remainder = divmod(col - 1, 26)
            result = chr(65 + remainder) + result
        return result

    def _a1(self, sheet_name: str, row: int, col: int) -> str:
        """Build an A1 notation string, e.g. 'Sheet1!B3'."""
        return f"'{sheet_name}'!{self._col_letter(col)}{row}"

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def read_range(self, sheet_name: str, start_row: int, start_col: int,
                   end_row: int, end_col: int) -> list[list[Any]]:
        """
        Read a rectangular range and return it as a 2-D list.

        Parameters
        ----------
        sheet_name  : Name of the tab/sheet.
        start_row   : Top row (1-based).
        start_col   : Left column (1-based).
        end_row     : Bottom row (1-based).
        end_col     : Right column (1-based).

        Returns
        -------
        List of rows; missing trailing cells are omitted by the API.
        """
        range_notation = (
            f"'{sheet_name}'!{self._col_letter(start_col)}{start_row}"
            f":{self._col_letter(end_col)}{end_row}"
        )
        result = (
            self._sheets.values()
            .get(spreadsheetId=self.spreadsheet_id, range=range_notation)
            .execute()
        )
        return result.get("values", [])
    
    def read_row(self, sheet_name: str, row: int, start_col: int, end_col: int) -> list[Any]:
        """Read a single row as a list of values."""
        try:
            return self.read_range(sheet_name, row, start_col, row, end_col)[0]
        except IndexError:
            return []

    def read_cell(self, sheet_name: str, row: int, col: int) -> Any:
        """Read a single cell value."""
        rows = self.read_range(sheet_name, row, col, row, col)
        return rows[0][0] if rows and rows[0] else None

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    def update_cell(self, sheet_name: str, row: int, col: int, value: Any) -> dict:
        """
        Write a single cell.

        Parameters
        ----------
        sheet_name : Name of the tab/sheet.
        row        : Row number (1-based).
        col        : Column number (1-based).
        value      : The value to write (string, number, bool, or None).

        Returns
        -------
        The API response dict.
        """
        return self.update_range(sheet_name, row, col, [[value]])

    def update_range(self, sheet_name: str, start_row: int, start_col: int,
                     values: list[list[Any]]) -> dict:
        """
        Write a 2-D list of values starting at (start_row, start_col).

        Parameters
        ----------
        sheet_name  : Name of the tab/sheet.
        start_row   : Top-left row (1-based).
        start_col   : Top-left column (1-based).
        values      : Nested list [[row0col0, row0col1, ...], [row1col0, ...], ...]

        Returns
        -------
        The API response dict.
        """
        end_row = start_row + len(values) - 1
        end_col = start_col + max(len(r) for r in values) - 1
        range_notation = (
            f"'{sheet_name}'!{self._col_letter(start_col)}{start_row}"
            f":{self._col_letter(end_col)}{end_row}"
        )
        body = {"values": values}
        result = (
            self._sheets.values()
            .update(
                spreadsheetId=self.spreadsheet_id,
                range=range_notation,
                valueInputOption="USER_ENTERED",
                body=body,
            )
            .execute()
        )
        time.sleep(1)
        return result

    def append_rows(self, sheet_name: str, values: list[list[Any]]) -> dict:
        """
        Append rows after the last row that contains data.

        Parameters
        ----------
        sheet_name : Name of the tab/sheet.
        values     : Rows to append.

        Returns
        -------
        The API response dict.
        """
        range_notation = f"'{sheet_name}'!A1"
        body = {"values": values}
        result = (
            self._sheets.values()
            .append(
                spreadsheetId=self.spreadsheet_id,
                range=range_notation,
                valueInputOption="USER_ENTERED",
                insertDataOption="INSERT_ROWS",
                body=body,
            )
            .execute()
        )
        return result
    
    def insert_row(self, sheet_name: str, row: int, values: list[Any]) -> dict:
        """
        Insert a single row at the specified position, shifting existing rows down.

        Parameters
        ----------
        sheet_name : Name of the tab/sheet.
        row        : Row number to insert at (1-based).
        values     : List of values for the new row.

        Returns
        -------
        The API response dict.
        """
        # First, insert an empty row to shift existing rows down
        self._sheets.batchUpdate(
            spreadsheetId=self.spreadsheet_id,
            body={
                "requests": [
                    {
                        "insertDimension": {
                            "range": {
                                "sheetId": self.get_sheet_id(sheet_name),
                                "dimension": "ROWS",
                                "startIndex": row - 1,
                                "endIndex": row,
                            },
                            "inheritFromBefore": True,
                        }
                    }
                ]
            },
        ).execute()

        # Then, update the newly inserted row with the provided values
        return self.update_range(sheet_name, row, 1, [values])

    def clear_range(self, sheet_name: str, start_row: int, start_col: int,
                    end_row: int, end_col: int) -> dict:
        """Clear all values in a rectangular range (formatting is preserved)."""
        range_notation = (
            f"'{sheet_name}'!{self._col_letter(start_col)}{start_row}"
            f":{self._col_letter(end_col)}{end_row}"
        )
        return (
            self._sheets.values()
            .clear(spreadsheetId=self.spreadsheet_id, range=range_notation)
            .execute()
        )
    
    def write_current_time_PDT(self, sheet_name: str, row: int, col: int, prefix: str = "") -> dict:
        from zoneinfo import ZoneInfo

        """Write the current timestamp to a specified cell in Pacific time."""
        pacific = ZoneInfo("America/Los_Angeles")
        now = datetime.now(pacific)
        label = "PDT" if now.dst() else "PST"
        #formatted = now.strftime(f"%Y-%m-%d %H:%M:%S {label}")
        formatted = now.strftime(f"%b %d, %Y %H:%M:%S {label}")
        if prefix:
            formatted = f"{prefix} {formatted}"

        return self.update_cell(sheet_name, row, col, formatted)
    


    # ------------------------------------------------------------------
    # Sheet (tab) management
    # ------------------------------------------------------------------

    def list_sheets(self) -> list[dict]:
        """
        Return metadata for every sheet/tab in the spreadsheet.

        Returns
        -------
        List of dicts with keys: sheetId, title, index, sheetType, gridProperties, …
        """
        meta = self._sheets.get(spreadsheetId=self.spreadsheet_id).execute()
        return [s["properties"] for s in meta.get("sheets", [])]

    def get_sheet_id(self, sheet_name: str) -> int:
        """
        Look up the numeric sheetId for a tab by its title.

        Raises
        ------
        ValueError if no sheet with that name exists.
        """
        for props in self.list_sheets():
            if props["title"] == sheet_name:
                return props["sheetId"]
        raise ValueError(f"Sheet '{sheet_name}' not found in spreadsheet.")

    def create_sheet(self, title: str, rows: int = 1000, cols: int = 26) -> dict:
        """
        Add a new tab to the spreadsheet.

        Parameters
        ----------
        title : Display name of the new sheet.
        rows  : Initial row count (default 1000).
        cols  : Initial column count (default 26).

        Returns
        -------
        The new sheet's properties dict (includes sheetId, index, …).
        """
        request = {
            "addSheet": {
                "properties": {
                    "title": title,
                    "gridProperties": {"rowCount": rows, "columnCount": cols},
                }
            }
        }
        response = (
            self._sheets.batchUpdate(
                spreadsheetId=self.spreadsheet_id,
                body={"requests": [request]},
            )
            .execute()
        )
        return response["replies"][0]["addSheet"]["properties"]

    def delete_sheet(self, sheet_name: str) -> dict:
        """
        Permanently delete a tab by name.

        Returns
        -------
        The batchUpdate API response.
        """
        sheet_id = self.get_sheet_id(sheet_name)
        request = {"deleteSheet": {"sheetId": sheet_id}}
        return (
            self._sheets.batchUpdate(
                spreadsheetId=self.spreadsheet_id,
                body={"requests": [request]},
            )
            .execute()
        )

    def rename_sheet(self, old_name: str, new_name: str) -> dict:
        """Rename a tab."""
        sheet_id = self.get_sheet_id(old_name)
        request = {
            "updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "title": new_name},
                "fields": "title",
            }
        }
        return (
            self._sheets.batchUpdate(
                spreadsheetId=self.spreadsheet_id,
                body={"requests": [request]},
            )
            .execute()
        )

    def copy_sheet(self, source_sheet_name: str, destination_title: str,
                destination_spreadsheet_id: str | None = None) -> dict:
        """
        Duplicate a sheet within the same spreadsheet (or to another one).

        The Google Sheets API copies a sheet by its numeric sheetId and places
        the copy at the end of the destination spreadsheet. This method then
        renames the copy to *destination_title* and moves it to the first
        (leftmost) position.

        Parameters
        ----------
        source_sheet_name         : Title of the tab to copy.
        destination_title         : Title for the new copy.
        destination_spreadsheet_id: Target spreadsheet ID. Defaults to the same
                                    spreadsheet.

        Returns
        -------
        The properties dict of the newly created sheet.
        """
        source_sheet_id = self.get_sheet_id(source_sheet_name)
        dest_id = destination_spreadsheet_id or self.spreadsheet_id

        new_props = (
            self._sheets.sheets()
            .copyTo(
                spreadsheetId=self.spreadsheet_id,
                sheetId=source_sheet_id,
                body={"destinationSpreadsheetId": dest_id},
            )
            .execute()
        )

        copied_sheet_id = new_props["sheetId"]

        # Resolve the client to use for the destination spreadsheet.
        if dest_id == self.spreadsheet_id:
            target_client = self
        else:
            target_client = GoogleSheetsClient.__new__(GoogleSheetsClient)
            target_client._service = self._service
            target_client.spreadsheet_id = dest_id

        # Rename and move to the leftmost position in one batchUpdate call.
        target_client._sheets.batchUpdate(
            spreadsheetId=dest_id,
            body={
                "requests": [
                    {
                        "updateSheetProperties": {
                            "properties": {
                                "sheetId": copied_sheet_id,
                                "title": destination_title,
                                "index": 0,
                            },
                            "fields": "title,index",
                        }
                    }
                ]
            },
        ).execute()

        new_props["title"] = destination_title
        new_props["index"] = 0
        return new_props


# ---------------------------------------------------------------------------
# Quick usage demo
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    CREDENTIALS = "service-account-key.json"          # ← path to your JSON key
    SPREADSHEET_ID = "1qvNzsT-5VPJcHsrtB3mNsXC6XHHD0QUrfFVvGcc637o"   # ← from the Sheets URL

    client = GoogleSheetsClient(CREDENTIALS, SPREADSHEET_ID)

    # --- List existing sheets ---
    print("Sheets:", [s["title"] for s in client.list_sheets()])

    # --- Update a single cell ---
    client.update_cell("Sheet1", row=1, col=1, value="Hello from Python!")
    print("Updated cell A1")

    # --- Write a range ---
    data = [
        ["Name", "Score", "Grade"],
        ["Alice",    95,     "A"],
        ["Bob",      82,     "B"],
        ["Carol",    78,     "C"],
    ]
    client.update_range("Sheet1", start_row=3, start_col=1, values=data)
    print("Wrote table starting at A3")

    # --- Append rows ---
    client.append_rows("Sheet1", [["Dave", 91, "A-"]])
    print("Appended a row")

    # --- Read back ---
    cell_value = client.read_cell("Sheet1", row=1, col=1)
    print("A1 value:", cell_value)

    # --- Create a new sheet ---
    new_sheet = client.create_sheet("Reports")
    print("Created sheet:", new_sheet["title"], "| id:", new_sheet["sheetId"])

    # --- Copy a sheet ---
    copied = client.copy_sheet("Sheet1", destination_title="Sheet1 Backup")
    print("Copied sheet:", copied["title"])

    # --- Rename a sheet ---
    client.rename_sheet("Reports", "Monthly Reports")
    print("Renamed sheet to 'Monthly Reports'")