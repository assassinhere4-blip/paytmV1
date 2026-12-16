#!/usr/bin/env python3
"""Flask REST API wrapper for JioRechargeSession."""

from __future__ import annotations

import os
import re
import time
from typing import Any

from flask import Flask, jsonify, request

from jio_recharge import CardInfo, JioRechargeSession


DEFAULT_PLAN = os.getenv("JIO_DEFAULT_PLAN", "1032484#1Z0002#Z0006RECHARGE1cb20")

app = Flask(__name__)
app.json.sort_keys = False


def _error_response(message: str, card: str = "unknown", status_code: int = 400, t0: float | None = None):
    elapsed = f"{max(0.0, time.monotonic() - t0):.2f}s" if t0 is not None else "0.00s"
    return (
        jsonify(
            {
                "card": card,
                "status": "error",
                "message": message,
                "time_taken": elapsed,
                "dev": "@Mod_By_Assassin",
            }
        ),
        status_code,
    )


def _extract_params() -> dict[str, Any]:
    if request.is_json:
        payload = request.get_json(silent=True) or {}
    else:
        payload = {}

    def pick(*keys: str, default: str = "") -> str:
        for k in keys:
            val = request.values.get(k)
            if val is not None and str(val).strip() != "":
                return str(val).strip()
            if k in payload and payload[k] is not None and str(payload[k]).strip() != "":
                return str(payload[k]).strip()
        return default

    return {
        "cc": pick("cc"),
        "mobile": pick("mobile", "number", "num"),
        "plan": pick("plan", "plan_key", "planKey", default=DEFAULT_PLAN),
        "name": pick("name", "holder", default="Card Holder"),
        "proxy": pick("proxy") or None,
    }


@app.get("/health")
def health():
    return jsonify({"status": "ok", "dev": "@Mod_By_Assassin"})


@app.route("/", methods=["GET", "POST"])
@app.route("/check", methods=["GET", "POST"])
def check_card():
    t0 = time.monotonic()
    params = _extract_params()
    cc_raw = params["cc"]
    if not cc_raw:
        return _error_response("Missing parameter: cc (number|mm|yyyy|cvv)", t0=t0)

    mobile_digits = re.sub(r"\D", "", params["mobile"])
    if not mobile_digits:
        return _error_response("Missing parameter: mobile (10-digit Jio number)", card=cc_raw, t0=t0)
    if len(mobile_digits) != 10:
        return _error_response("Invalid mobile number: must be 10 digits", card=cc_raw, t0=t0)

    try:
        card = CardInfo.parse(cc_raw, holder_name=params["name"])
    except ValueError as exc:
        return _error_response(str(exc), card=cc_raw, t0=t0)

    try:
        result = JioRechargeSession(
            mobile=mobile_digits,
            plan_key=params["plan"],
            card=card,
            proxy=params["proxy"],
        ).run()
        return jsonify(result), 200
    except ValueError as exc:
        return _error_response(str(exc), card=cc_raw, t0=t0)
    except Exception as exc:
        return _error_response(str(exc), card=cc_raw, status_code=500, t0=t0)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
