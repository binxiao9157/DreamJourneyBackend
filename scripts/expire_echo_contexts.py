"""Preview or expire bounded batches of Echo contexts, answer bodies and retry receipts."""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.owner_truth_echo_conversation_context import PostgresOwnerTruthEchoConversationContextRepository


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and os.environ.get("ECHO_CONTEXT_EXPIRY_PAUSED") == "1":
        print(json.dumps(dict(status="paused")))
        return
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        print(json.dumps(dict(status="alert", failure="missingDatabaseURL")), file=sys.stderr)
        raise SystemExit(1)
    for attempt in range(1, 4):
        try:
            with psycopg.connect(database_url, connect_timeout=3) as conn:
                conn.execute("SET LOCAL statement_timeout = '3s'")
                result = PostgresOwnerTruthEchoConversationContextRepository(conn).expire_batch(apply=args.apply)
            print(json.dumps(dict(status="completed" if args.apply else "preview",
                                  consecutiveFailures=0, **result)))
            return
        except psycopg.Error as error:
            print(json.dumps(dict(status="alert" if attempt == 3 else "retry",
                                  failure=type(error).__name__, consecutiveFailures=attempt)), file=sys.stderr)
            if attempt == 3:
                raise SystemExit(1)
            time.sleep(attempt)


if __name__ == "__main__":
    main()
