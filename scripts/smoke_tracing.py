"""
Tracing smoke test (plan item 0.7): sends one trace (a parent span and a child span),
then checks that it was delivered. Exits non-zero on any failure.

    python -m scripts.smoke_tracing --console          # print spans, no Docker needed
    python -m scripts.smoke_tracing                    # send to the OTLP endpoint (Phoenix)
    python -m scripts.smoke_tracing --check-phoenix    # ...and confirm Phoenix stored it

Start the local trace viewer first (Arize Phoenix; needs Docker Desktop running).
Phoenix 22+ turns login on by default. Locally we make it reachable only from this
machine (127.0.0.1) and turn login and telemetry off:
    docker run -d --name phoenix -p 127.0.0.1:6006:6006 \
        -e PHOENIX_ENABLE_AUTH=false -e PHOENIX_TELEMETRY_ENABLED=false \
        arizephoenix/phoenix:latest
Then open http://localhost:6006 and look for the "paperpilot" project.

To keep Phoenix login on instead, create an API key in Phoenix and set
    OTEL_EXPORTER_OTLP_TRACES_HEADERS=authorization=Bearer%20<your-key>
in .env (the OpenTelemetry exporter reads this variable automatically).

Exit codes: 0 delivered, 1 tracing could not start, 2 export failed,
            3 Phoenix did not return the trace.
"""
import argparse
import sys
import time

from src.config import OTLP_TRACES_ENDPOINT, SERVICE_NAME
from src.tracing import flush, get_tracer, init_tracing, shutdown_tracing


def _check_phoenix(trace_id_hex: str, endpoint: str, project: str) -> bool:
    import requests

    base = endpoint.split("/v1/traces")[0]
    url = f"{base}/v1/projects/{project}/spans"
    for _ in range(10):  # Phoenix ingests asynchronously; give it a few seconds
        try:
            resp = requests.get(url, params={"limit": 100}, timeout=5)
            if resp.status_code == 200:
                ids = {(s.get("context") or {}).get("trace_id", "") for s in resp.json().get("data", [])}
                if trace_id_hex in ids:
                    print(f"Phoenix stored trace {trace_id_hex} in project '{project}'.")
                    return True
            else:
                print(f"Phoenix API returned HTTP {resp.status_code}: {resp.text[:200]}")
        except requests.RequestException as exc:
            print(f"Phoenix API not reachable: {exc}")
        time.sleep(1)
    print(f"Trace {trace_id_hex} not found in Phoenix project '{project}'.")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--console", action="store_true", help="print spans instead of sending them")
    parser.add_argument("--check-phoenix", action="store_true", help="confirm the trace arrived in Phoenix")
    args = parser.parse_args()

    exporter = "console" if args.console else "otlp"
    if not init_tracing(enabled=True, exporter=exporter):
        print("Tracing could not be started.")
        return 1

    tracer = get_tracer("paperpilot.smoke_test")
    with tracer.start_as_current_span("smoke_test") as root:
        root.set_attribute("paperpilot.plan_item", "0.7")
        trace_id_hex = format(root.get_span_context().trace_id, "032x")
        with tracer.start_as_current_span("smoke_test.child_step") as child:
            child.set_attribute("paperpilot.step", "sleep_50ms")
            time.sleep(0.05)

    report = flush()
    shutdown_tracing()
    target = OTLP_TRACES_ENDPOINT if exporter == "otlp" else "console"
    if report["failed"] or report["exported"] < 2:
        print(f"FAILED: export to {target}: exported={report['exported']} failed={report['failed']} "
              f"error={report['last_error']}")
        return 2
    print(f"Delivered 1 trace ({report['exported']} spans) to {target}. trace_id={trace_id_hex}")

    if args.check_phoenix and not _check_phoenix(trace_id_hex, OTLP_TRACES_ENDPOINT, SERVICE_NAME):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
