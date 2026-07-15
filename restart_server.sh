#!/bin/bash
cd ~/HappyReturn

# Kill whatever's on port 4998, if anything
PID=$(lsof -t -i:4998)
if [ -n "$PID" ]; then
    kill $PID
    sleep 2
fi

# Start the server, logging output
nohup python3 -u happyreturnwebhook.py >> ~/HappyReturn/server.log 2>&1 &
