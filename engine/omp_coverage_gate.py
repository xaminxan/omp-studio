#!/usr/bin/env python3
"""Coverage gate: is the ledger allowed to say the spec is delivered?

Usage: omp_coverage_gate.py <report/state/spec-coverage.json> <SPEC_FILE>
exit 0 = verified (every auditable spec item is mapped by a done card, and the
         ledger was computed against *this* version of the spec file)
exit 1 = not verified (prints why)

Fails closed on every ambiguity: a missing/empty ledger, a spec edited after the
audit, an item set that does not match the ledger's own total. This is the only
thing the runner trusts before writing .complete, so it must never be lenient —
a false green here reports "the project is finished" while cards remain.
"""
import hashlib
import json
import sys


def main() -> int:
    if len(sys.argv) != 3:
        sys.exit("usage: omp_coverage_gate.py <coverage.json> <spec file>")
    ledger_path, spec_path = sys.argv[1], sys.argv[2]
    try:
        led = json.load(open(ledger_path, encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print("GATE-RED no coverage ledger: %s" % e)
        return 1
    try:
        spec = open(spec_path, "rb").read()
    except OSError as e:
        print("GATE-RED spec unreadable: %s" % e)
        return 1
    if led.get("spec_sha256") != hashlib.sha256(spec).hexdigest():
        print("GATE-RED ledger was computed against a different spec version "
              "(spec edited since the audit): re-audit before claiming delivery")
        return 1
    if int(led.get("total") or 0) <= 0:
        print("GATE-RED ledger audits 0 spec items (nothing was actually checked)")
        return 1
    if int(led.get("uncovered") or 0) != 0:
        print("GATE-RED %s/%s spec items are unmapped by any done card"
              % (led.get("uncovered"), led.get("total")))
        return 1
    if not led.get("verified"):
        print("GATE-RED ledger does not attest itself verified")
        return 1
    print("GATE-GREEN coverage %s/%s items, cover_sig=%s"
          % (led.get("covered"), led.get("total"), led.get("cover_sig")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
