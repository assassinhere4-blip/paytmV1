#!/usr/bin/env python3
"""
Jio Prepaid Recharge & JioPG/Paytm 3DS2 Checkout Automation.
Every run initializes a fresh session and mints a new Authorization JWT.
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import re
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import requests


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)


@dataclass
class CardInfo:
    number: str
    expiry_month: str
    expiry_year: str
    cvv: str
    holder_name: str = "Card Holder"

    @classmethod
    def parse(cls, raw: str, holder_name: str = "Card Holder") -> "CardInfo":
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) < 4:
            raise ValueError("Card must be in format number|mm|yyyy|cvv")
        number = re.sub(r"\D", "", parts[0])
        month = re.sub(r"\D", "", parts[1]).zfill(2)
        year = re.sub(r"\D", "", parts[2])
        if len(year) == 2:
            year = "20" + year
        cvv = re.sub(r"\D", "", parts[3])
        if len(number) < 13 or len(year) != 4 or not cvv:
            raise ValueError("Invalid card parameters")
        return cls(
            number=number,
            expiry_month=month,
            expiry_year=year,
            cvv=cvv,
            holder_name=holder_name,
        )

    @property
    def prefix(self) -> str:
        return self.number[:6]

    def card_meta(self) -> tuple[str, str, str]:
        """Return (customerCardTypeValue, cardType, cardTypeText) from BIN."""
        first = self.number[0]
        if first == "4":
            return ("visa", "ic_visa", "VISA_CARD")
        if first in ("5", "2"):
            return ("mastercard", "ic_mastercard", "MASTER_CARD")
        if first in ("6", "8"):
            return ("rupay", "ic_rupay", "RUPAY_CARD")
        return ("visa", "ic_visa", "VISA_CARD")


def classify_paytm_outcome(pt_json: dict[str, Any]) -> tuple[str, str]:
    """Map Paytm processTransaction JSON into (status, message)."""
    body = pt_json.get("body") or {}
    txn = body.get("txnInfo") or {}
    res_info = body.get("resultInfo") or {}

    # Only mark charged when txnInfo confirms TXN_SUCCESS (never from resultInfo.resultStatus=="S" alone).
    txn_status = str(txn.get("STATUS") or "").upper()
    res_status = str(res_info.get("resultStatus") or "").upper()
    resp_msg = str(txn.get("RESPMSG") or res_info.get("resultMsg") or "").strip()
    resp_code = str(txn.get("RESPCODE") or res_info.get("resultCode") or "").strip()
    low = resp_msg.lower()

    if txn_status == "TXN_SUCCESS" or (txn and resp_code == "01"):
        return ("charged", resp_msg or "Payment Successfully")

    if any(k in low for k in ("insufficient", "enough balance", "low balance", "limit", "cvv", "otp", "3ds", "authentication")):
        return ("approved", f"{resp_msg} ({resp_code})" if resp_code else resp_msg)

    if txn_status == "TXN_FAILURE" or res_status == "F":
        return ("dead", f"{resp_msg} ({resp_code})" if resp_code else (resp_msg or "Transaction Failed"))

    return ("error", f"{resp_msg} ({resp_code})" if resp_code else (resp_msg or "Unclassified gateway response"))


def parse_html_form(body: str, base_url: str = "") -> tuple[str, str, dict[str, str]] | None:
    """Extract (method, action_url, inputs_dict) from the first HTML <form>."""
    form_m = re.search(r"<form\b[^>]*>(.*?)</form>", body, re.I | re.S)
    if not form_m:
        return None

    form_tag_m = re.search(r"<form\b([^>]*)>", body, re.I | re.S)
    attrs = form_tag_m.group(1) if form_tag_m else ""

    action_m = re.search(r'action=["\']([^"\']*)["\']', attrs, re.I)
    method_m = re.search(r'method=["\']([^"\']*)["\']', attrs, re.I)
    action = html_lib.unescape(action_m.group(1)) if action_m else base_url
    if base_url and not action.startswith(("http://", "https://")):
        action = urljoin(base_url, action)
    method = (method_m.group(1) if method_m else "POST").upper()

    inputs: dict[str, str] = {}
    for inp_m in re.finditer(r"<input\b([^>]+)>", form_m.group(1), re.I):
        tag = inp_m.group(1)
        name_m = re.search(r'name=["\']([^"\']+)["\']', tag, re.I)
        if not name_m:
            continue
        val_m = re.search(r'value=["\']([^"\']*)["\']', tag, re.I)
        inputs[name_m.group(1)] = html_lib.unescape(val_m.group(1)) if val_m else ""

    return method, action, inputs


class JioRechargeSession:
    def __init__(
        self,
        mobile: str,
        plan_key: str,
        card: CardInfo,
        proxy: str | None = None,
        timeout: int = 20,
    ) -> None:
        self.mobile = re.sub(r"\D", "", mobile)
        self.plan_key = plan_key
        self.card = card
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept-Language": "en-GB,en;q=0.9,en-US;q=0.8",
                "sec-ch-ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
            }
        )
        if proxy:
            clean = re.sub(r"^https?://", "", proxy.strip(), flags=re.I)
            parts = clean.split(":", 3)
            if len(parts) == 4:
                proxy_url = f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
            elif len(parts) == 2:
                proxy_url = f"http://{parts[0]}:{parts[1]}"
            else:
                raise ValueError("Proxy must be host:port or host:port:user:pass")
            self.session.proxies.update({"http": proxy_url, "https": proxy_url})

        self.plans_referer = (
            "https://www.jio.com/selfcare/recharge/mobility/plans/"
            f"?serviceType=mobility&serviceId={self.mobile}&next=PREPAID&billingType=PREPAID&entrysource=Widget"
        )

    def run(self) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            # Step 1-2: Cold landing + number lookup (mints fresh Authorization JWT)
            self.session.get("https://www.jio.com/selfcare/recharge", timeout=self.timeout)
            r_num = self.session.get(
                f"https://www.jio.com/api/jio-recharge-service/recharge/mobility/number/{self.mobile}",
                headers={"Accept": "application/json, text/plain, */*", "Referer": "https://www.jio.com/"},
                timeout=self.timeout,
            )
            r_num.raise_for_status()
            if "Authorization" not in self.session.cookies:
                raise RuntimeError("Fresh Authorization JWT not issued by number lookup")

            # Step 4: Register plan selection
            r_buy = self.session.post(
                "https://www.jio.com/api/jio-recharge-service/recharge/buy",
                headers={
                    "Accept": "*/*",
                    "Content-Type": "application/json",
                    "Origin": "https://www.jio.com",
                    "Referer": self.plans_referer,
                },
                json={"planKey": self.plan_key, "selectedService": self.mobile},
                timeout=self.timeout,
            )
            r_buy.raise_for_status()

            # Step 5: Create order + fetch jiocommon/redirect URL
            r_pay = self.session.post(
                "https://www.jio.com/api/jio-recharge-service/recharge/pay",
                headers={
                    "Accept": "*/*",
                    "Content-Type": "application/json",
                    "Origin": "https://www.jio.com",
                    "Referer": self.plans_referer,
                },
                json={
                    "addonPlanKeys": [],
                    "flexiTopupFlow": False,
                    "servicePlanList": [
                        {"planKey": self.plan_key, "quantity": 1, "serviceId": self.mobile}
                    ],
                },
                timeout=self.timeout,
            )
            r_pay.raise_for_status()
            pay_url = r_pay.json().get("paymentURL")
            if not pay_url:
                raise RuntimeError(f"Missing paymentURL in recharge/pay: {r_pay.text[:300]}")

            # Step 6-7: jiocommon/redirect -> auto-submit form to pay.jio.com/jiopg/v1/payment-options -> JpgWebApp/home
            r_redir = self.session.get(pay_url, headers={"Referer": self.plans_referer}, timeout=self.timeout)
            r_redir.raise_for_status()
            form1 = parse_html_form(r_redir.text, r_redir.url)
            if not form1:
                raise RuntimeError("Redirect form not found in jiocommon/redirect")

            _, act1, inp1 = form1
            r_home = self.session.post(
                act1,
                data=inp1,
                headers={"Origin": "https://www.jio.com", "Referer": "https://www.jio.com/"},
                allow_redirects=True,
                timeout=self.timeout,
            )
            r_home.raise_for_status()

            # Step 8: Open add-new-card page
            self.session.get(
                "https://pay.jio.com/JpgWebApp/add-new-card/",
                headers={"Referer": r_home.url},
                timeout=self.timeout,
            )

            # Step 9: BIN/prefix check -> mints SC_ token
            r_auth = self.session.post(
                "https://pay.jio.com/jiopg/v1/authorize-card-operation",
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Origin": "https://pay.jio.com",
                    "Referer": "https://pay.jio.com/JpgWebApp/add-new-card/",
                },
                json={
                    "paymentMode": "CCDC",
                    "cardPrefix": self.card.prefix,
                    "isEMISelected": False,
                    "viewOffer": False,
                    "skuCode": None,
                    "copco": None,
                    "isStoreCreditSelected": None,
                },
                timeout=self.timeout,
            )
            r_auth.raise_for_status()
            auth_data = r_auth.json()
            sc_token = auth_data.get("token")
            if not sc_token:
                raise RuntimeError(f"authorize-card-operation failed: {r_auth.text[:300]}")

            # Step 10: Submit card details to on-ccdc-confirmation
            cust_type, card_type, card_type_text = self.card.card_meta()
            r_conf = self.session.post(
                auth_data.get("invokeUrl") or "https://pay.jio.com/jpgpciapp/v1/on-ccdc-confirmation",
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Origin": "https://pay.jio.com",
                    "Referer": "https://pay.jio.com/JpgWebApp/add-new-card/",
                    "x-token": sc_token,
                },
                json={
                    "cvvNumber": self.card.cvv,
                    "cashBackApplied": auth_data.get("cashBackApplied", "N"),
                    "isTrxnStatusCheckEnable": auth_data.get("isTrxnStatusCheckEnable", "N"),
                    "seqId": auth_data.get("seqId", ""),
                    "ccRoutePg": auth_data.get("ccRoutePg") or "",
                    "customerCardTypeValue": cust_type,
                    "paymentMode": "CCDC",
                    "offerAppliedByCust": False,
                    "viewOffer": False,
                    "cardType": card_type,
                    "cardNumber": self.card.number,
                    "cardTypeText": card_type_text,
                    "expiryMonth": self.card.expiry_month,
                    "expiryYear": self.card.expiry_year,
                    "cardHolderName": self.card.holder_name,
                    "userCardSaveConsent": False,
                    "browserDetails": None,
                },
                timeout=self.timeout,
            )
            r_conf.raise_for_status()
            conf_data = r_conf.json()
            html_form = conf_data.get("htmlForm") or ""
            if not html_form:
                raw_msg = (
                    conf_data.get("message")
                    or conf_data.get("errorMessage")
                    or conf_data.get("errorDesc")
                    or conf_data.get("statusMessage")
                    or "No Paytm redirect form returned"
                )
                return {
                    "card": f"{self.card.number}|{self.card.expiry_month}|{self.card.expiry_year}|{self.card.cvv}",
                    "status": "error" if not conf_data.get("status") else "submitted",
                    "message": str(raw_msg).strip(),
                    "time_taken": f"{time.monotonic() - t0:.2f}s",
                    "raw": conf_data,
                    "dev": "@Mod_By_Assassin",
                }

            # Step 11: Paytm selectCurrencyPage
            form2 = parse_html_form(html_form, "https://pay.jio.com/")
            if not form2:
                raise RuntimeError("Could not parse Paytm form from on-ccdc-confirmation")
            _, act2, inp2 = form2
            r_sel = self.session.post(
                act2,
                data=inp2,
                headers={"Origin": "https://pay.jio.com", "Referer": "https://pay.jio.com/"},
                allow_redirects=True,
                timeout=self.timeout,
            )

            # Step 11b: Handle Paytm DCC selectCurrencyPage (embedded "pay":{...} JSON -> processTransaction)
            form3 = parse_html_form(r_sel.text, r_sel.url)
            if not form3:
                pay_idx = r_sel.text.find('"pay":{"actionUrl"')
                if pay_idx == -1:
                    return {
                        "status": "gateway_response",
                        "url": r_sel.url,
                        "http_code": r_sel.status_code,
                        "time_taken": f"{time.monotonic() - t0:.2f}s",
                    }
                pay_cfg, _ = json.JSONDecoder().raw_decode(r_sel.text, pay_idx + 6)
                pt_body = dict(pay_cfg.get("body") or {})
                pt_body["dccSelectedByUser"] = False
                pt_body["paymentCallFromDccPage"] = True
                pt_body["threeDSDetails"] = {
                    "httpBrowserLanguage": "en-GB",
                    "httpBrowserJavaEnabled": False,
                    "httpBrowserJavaScriptEnabled": True,
                    "httpBrowserColorDepth": 24,
                    "httpBrowserScreenHeight": 768,
                    "httpBrowserScreenWidth": 1366,
                    "httpBrowserTimeDifference": -330,
                    "browserName": USER_AGENT,
                    "userAgent": USER_AGENT,
                    "cookiesAccepted": True,
                    "httpAcceptContent": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "ipAddress": "",
                    "fingerprintSessionId": str(uuid.uuid4()),
                }

                r_pt = self.session.post(
                    pay_cfg["actionUrl"],
                    headers={
                        "Accept": "*/*",
                        "Content-Type": "application/json;charset=UTF-8",
                        "Origin": "https://securegw.paytmpayments.in",
                        "Referer": r_sel.url,
                    },
                    json={"head": pay_cfg.get("headers", {}), "body": pt_body},
                    timeout=self.timeout,
                )
                r_pt.raise_for_status()
                pt_json = r_pt.json()
                pt_res_body = pt_json.get("body") or {}
                bank_form = pt_res_body.get("bankForm") or {}
                redir_form = bank_form.get("redirectForm") if isinstance(bank_form.get("redirectForm"), dict) else None

                if redir_form and redir_form.get("actionUrl") and isinstance(redir_form.get("content"), dict):
                    form3 = (
                        (redir_form.get("method") or "POST").upper(),
                        redir_form["actionUrl"],
                        {k: str(v) for k, v in redir_form["content"].items()},
                    )
                elif bank_form.get("actionUrl") and isinstance(bank_form.get("content"), dict):
                    form3 = (
                        (bank_form.get("method") or "POST").upper(),
                        bank_form["actionUrl"],
                        {k: str(v) for k, v in bank_form["content"].items()},
                    )
                elif pt_res_body.get("callbackUrl") and isinstance(pt_res_body.get("content"), dict):
                    form3 = (
                        (pt_res_body.get("method") or "POST").upper(),
                        pt_res_body["callbackUrl"],
                        {k: str(v) for k, v in pt_res_body["content"].items()},
                    )
                elif isinstance(pt_res_body.get("redirectForm"), str):
                    form3 = parse_html_form(pt_res_body["redirectForm"], r_pt.url)
                else:
                    mapped_status, mapped_msg = classify_paytm_outcome(pt_json)
                    txn = pt_res_body.get("txnInfo") or {}
                    jio_msg = self._fetch_jio_callback_msg(pt_res_body.get("callBackUrl") or pt_res_body.get("callbackUrl"))
                    return {
                        "card": f"{self.card.number}|{self.card.expiry_month}|{self.card.expiry_year}|{self.card.cvv}",
                        "status": mapped_status,
                        "message": jio_msg or mapped_msg,
                        "gateway_message": mapped_msg,
                        "order_id": txn.get("ORDERID") or inp2.get("orderId"),
                        "amount": txn.get("TXNAMOUNT"),
                        "time_taken": f"{time.monotonic() - t0:.2f}s",
                        "dev": "@Mod_By_Assassin",
                    }
            _, act3, inp3 = form3
            r_cap = self.session.post(
                act3,
                data=inp3,
                headers={"Origin": "https://securegw.paytmpayments.in", "Referer": "https://securegw.paytmpayments.in/"},
                allow_redirects=True,
                timeout=self.timeout,
            )

            # Step 12-13: Handle captureform/v1 APP_DATA (optional 3ds-method iFrame + capturebrowserdetails/v1)
            next_url = r_cap.url
            next_text = r_cap.text
            app_m = re.search(r"var\s+APP_DATA\s*=\s*'([^']+)'", r_cap.text)
            if app_m:
                app_raw = app_m.group(1).replace("\\'", "'")
                app_data = json.loads(app_raw)
                iframe_form = app_data.get("iFrameform")
                cb_form = app_data.get("callbackForm")

                if isinstance(iframe_form, dict) and iframe_form.get("actionUrl"):
                    try:
                        self.session.post(
                            iframe_form["actionUrl"],
                            data={k: str(v) for k, v in (iframe_form.get("content") or {}).items()},
                            headers={"Origin": "https://secure.paytmpayments.com", "Referer": r_cap.url},
                            timeout=6,
                        )
                    except Exception:
                        pass
                    time.sleep(2.5)

                if isinstance(cb_form, dict) and cb_form.get("actionUrl"):
                    cb_data = {k: str(v) for k, v in (cb_form.get("content") or {}).items()}
                    cb_data.update(
                        {
                            "httpBrowserLanguage": "en-GB",
                            "httpBrowserJavaEnabled": "false",
                            "httpBrowserJavaScriptEnabled": "true",
                            "httpBroswerColorDepth": "24",
                            "httpBroswerScreenHeight": "768",
                            "httpBrowserScreenWidth": "1366",
                            "httpBrowserTimeDifference": "-330",
                            "browserName": USER_AGENT,
                            "userAgentBrowserValue": USER_AGENT,
                        }
                    )
                    r_bd = self.session.post(
                        cb_form["actionUrl"],
                        data=cb_data,
                        headers={"Origin": "https://secure.paytmpayments.com", "Referer": r_cap.url},
                        allow_redirects=True,
                        timeout=self.timeout,
                    )
                    next_url = r_bd.url
                    next_text = r_bd.text
            else:
                form4 = parse_html_form(r_cap.text, r_cap.url)
                if form4 and "capturebrowserdetails" in form4[1]:
                    _, act4, inp4 = form4
                    inp4.update(
                        {
                            "httpBrowserLanguage": "en-GB",
                            "httpBrowserJavaEnabled": "false",
                            "httpBrowserJavaScriptEnabled": "true",
                            "httpBroswerColorDepth": "24",
                            "httpBroswerScreenHeight": "768",
                            "httpBrowserScreenWidth": "1366",
                            "httpBrowserTimeDifference": "-330",
                            "browserName": USER_AGENT,
                            "userAgentBrowserValue": USER_AGENT,
                        }
                    )
                    r_bd = self.session.post(
                        act4,
                        data=inp4,
                        headers={"Origin": "https://secure.paytmpayments.com", "Referer": r_cap.url},
                        allow_redirects=True,
                        timeout=self.timeout,
                    )
                    next_url = r_bd.url
                    next_text = r_bd.text

            # Step 14-16: Follow hidden form redirects (bankresponse -> transactionStatus -> myjio-b2b-callback)
            callback_url_seen = next_url if "myjio-b2b-callback" in next_url else None
            for _ in range(5):
                if "myjio-b2b-callback" in next_url or "selfcare/recharge/status" in next_url:
                    break
                # True ACS OTP challenge (not Paytm's captureform/capturebrowserdetails)
                if "challengeRequestBrowser" in next_url or ("acs." in next_url and "3ds-method" not in next_url):
                    return {
                        "card": f"{self.card.number}|{self.card.expiry_month}|{self.card.expiry_year}|{self.card.cvv}",
                        "status": "3ds_challenge",
                        "message": "3DS/OTP Challenge Required",
                        "final_url": next_url,
                        "order_id": inp2.get("orderId"),
                        "mid": inp2.get("mid"),
                        "time_taken": f"{time.monotonic() - t0:.2f}s",
                        "dev": "@Mod_By_Assassin",
                    }
                next_form = parse_html_form(next_text, next_url)
                if not next_form:
                    break
                f_method, f_action, f_inputs = next_form
                # Interactive OTP/password form
                if "creq" in f_inputs or "challenge" in f_action.lower() or "acs." in f_action.lower():
                    return {
                        "card": f"{self.card.number}|{self.card.expiry_month}|{self.card.expiry_year}|{self.card.cvv}",
                        "status": "3ds_challenge",
                        "message": "3DS/OTP Challenge Required",
                        "final_url": f_action,
                        "order_id": inp2.get("orderId"),
                        "mid": inp2.get("mid"),
                        "time_taken": f"{time.monotonic() - t0:.2f}s",
                        "dev": "@Mod_By_Assassin",
                    }
                origin_host = f"{urlparse(next_url).scheme}://{urlparse(next_url).netloc}"
                if f_method == "GET":
                    r_hop = self.session.get(f_action, params=f_inputs, headers={"Referer": next_url}, allow_redirects=True, timeout=self.timeout)
                else:
                    r_hop = self.session.post(f_action, data=f_inputs, headers={"Origin": origin_host, "Referer": origin_host + "/"}, allow_redirects=True, timeout=self.timeout)
                for hist in r_hop.history:
                    if "myjio-b2b-callback" in hist.url:
                        callback_url_seen = hist.url
                if "myjio-b2b-callback" in r_hop.url:
                    callback_url_seen = r_hop.url
                next_url = r_hop.url
                next_text = r_hop.text

            # Parse final callback / transactionStatus outcome
            if callback_url_seen or "myjio-b2b-callback" in next_url or "selfcare/recharge/status" in next_url:
                src_url = callback_url_seen or next_url
                qs = parse_qs(urlparse(src_url).query)
                err_msg = (qs.get("errorMessage") or [None])[0]
                err_code = (qs.get("errorCode") or [None])[0]
                already_on_jio = "selfcare/recharge/status" in next_url
                jio_msg = self._fetch_jio_callback_msg(
                    callback_url_seen if not already_on_jio else None,
                    already_visited=already_on_jio,
                )
                gw_msg = f"{err_msg} ({err_code})" if err_msg and err_code else err_msg
                qs_status = str((qs.get("status") or qs.get("STATUS") or qs.get("txnStatus") or [""])[0]).upper()
                final_msg = gw_msg or jio_msg or ("Payment Successful" if qs_status == "TXN_SUCCESS" else "Payment Failed")
                low_msg = final_msg.lower()
                is_neg = any(neg in low_msg for neg in ("not ", "fail", "unable", "could not", "cancel", "decline", "error"))
                if qs_status == "TXN_SUCCESS" or (
                    not err_msg
                    and not err_code
                    and not is_neg
                    and any(ok in low_msg for ok in ("success", "completed", "paid", "recharged"))
                ):
                    st = "charged"
                    if final_msg == "Payment Failed":
                        final_msg = "Payment Successful"
                elif any(k in low_msg for k in ("insufficient", "enough balance", "low balance", "limit", "cvv", "otp")):
                    st = "approved"
                else:
                    st = "dead"
                return {
                    "card": f"{self.card.number}|{self.card.expiry_month}|{self.card.expiry_year}|{self.card.cvv}",
                    "status": st,
                    "message": final_msg,
                    "jio_message": jio_msg,
                    "final_url": src_url,
                    "order_id": inp2.get("orderId"),
                    "mid": inp2.get("mid"),
                    "time_taken": f"{time.monotonic() - t0:.2f}s",
                    "dev": "@Mod_By_Assassin",
                }

            return {
                "card": f"{self.card.number}|{self.card.expiry_month}|{self.card.expiry_year}|{self.card.cvv}",
                "status": "gateway_response",
                "message": "Unhandled gateway page",
                "final_url": next_url,
                "snippet": next_text[:500],
                "order_id": inp2.get("orderId"),
                "mid": inp2.get("mid"),
                "time_taken": f"{time.monotonic() - t0:.2f}s",
                "dev": "@Mod_By_Assassin",
            }
        except Exception as exc:
            return {
                "card": f"{self.card.number}|{self.card.expiry_month}|{self.card.expiry_year}|{self.card.cvv}",
                "status": "error",
                "message": str(exc),
                "time_taken": f"{time.monotonic() - t0:.2f}s",
                "dev": "@Mod_By_Assassin",
            }

    def _fetch_jio_callback_msg(self, callback_url: str | None, already_visited: bool = False) -> str | None:
        """Follow myjio-b2b-callback and query get-transactionstatus-msg for Jio reason text."""
        if not callback_url and not already_visited:
            return None
        try:
            if callback_url and not already_visited:
                self.session.get(
                    callback_url,
                    headers={"Referer": "https://securegw.paytmpayments.in/"},
                    allow_redirects=True,
                    timeout=self.timeout,
                )
            r_msg = self.session.get(
                "https://pay.jio.com/jiopg/v1/get-transactionstatus-msg",
                headers={"Accept": "application/json", "Content-Type": "application/json", "Referer": "https://pay.jio.com/JpgWebApp/home/"},
                timeout=self.timeout,
            )
            if r_msg.ok:
                data = r_msg.json()
                for key in ("message", "statusMessage", "errorMessage", "msg", "description"):
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        except Exception:
            return None
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Jio Prepaid Recharge Automation")
    parser.add_argument("--mobile", required=True, help="10-digit Jio mobile number")
    parser.add_argument("--plan", default="1032484#1Z0002#Z0006RECHARGE1cb20", help="Jio planKey")
    parser.add_argument("--cc", required=True, help="Card as number|mm|yyyy|cvv")
    parser.add_argument("--name", default="Card Holder", help="Cardholder name")
    parser.add_argument("--proxy", default=None, help="Optional proxy host:port:user:pass")
    args = parser.parse_args()

    card = CardInfo.parse(args.cc, holder_name=args.name)
    res = JioRechargeSession(
        mobile=args.mobile,
        plan_key=args.plan,
        card=card,
        proxy=args.proxy,
    ).run()
    print(json.dumps(res, indent=2))
    return 0 if res.get("status") != "error" else 1


if __name__ == "__main__":
    sys.exit(main())
