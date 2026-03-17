from flask import Flask, request, jsonify
import requests
import json
import base64
import time
from datetime import datetime, timezone
import os
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)

# PayHero Configuration
PAYHERO_API = os.getenv("PAYHERO_API", "https://backend.payhero.co.ke/api/v2")
PAYHERO_USERNAME = os.getenv("PAYHERO_USERNAME", "")
PAYHERO_PASSWORD = os.getenv("PAYHERO_PASSWORD", "")
PAYHERO_CHANNEL_ID = os.getenv("PAYHERO_CHANNEL_ID", "")
CALLBACK_URL = os.getenv("CALLBACK_URL", "https://smartcart-server-2.onrender.com")

# Payment expiry: match NodeMCU MAX_WAIT_TIME (120s) + small buffer
PAYMENT_EXPIRY_SECONDS = 150

# In-memory payment storage (use database in production)
payments = {}

def log_message(msg):
    timestamp = datetime.now().isoformat()
    print(f"[{timestamp}] {msg}")

def get_payhero_auth():
    credentials = f"{PAYHERO_USERNAME}:{PAYHERO_PASSWORD}"
    encoded = base64.b64encode(credentials.encode()).decode()
    return f"Basic {encoded}"

def expire_stale_payments():
    """Mark QUEUED payments older than PAYMENT_EXPIRY_SECONDS as FAILED."""
    now = time.time()
    for phone, payment in payments.items():
        if payment["status"] == "QUEUED" and (now - payment["created_at"]) > PAYMENT_EXPIRY_SECONDS:
            payment["status"] = "FAILED"
            log_message(f"Payment for {phone} expired and marked FAILED")

def initiate_stk_push(phone, amount, order_id):
    """Initiate M-Pesa STK Push via PayHero"""
    try:
        headers = {
            "Authorization": get_payhero_auth(),
            "Content-Type": "application/json"
        }

        payload = {
            "amount": amount,
            "phone_number": phone,
            "channel_id": int(PAYHERO_CHANNEL_ID),
            "provider": "m-pesa",
            "external_reference": order_id,
            "customer_name": "SmartCart Customer",
            "callback_url": CALLBACK_URL
        }

        log_message(f"Initiating PayHero STK Push: {phone}, KES {amount}")

        response = requests.post(
            f"{PAYHERO_API}/payments",
            headers=headers,
            json=payload,
            timeout=10
        )

        log_message(f"PayHero Response: {response.status_code} - {response.text}")

        if response.status_code in [200, 201]:
            data = response.json()
            return {
                "success": True,
                "reference": data.get("reference"),
                "checkout_request_id": data.get("CheckoutRequestID"),
                "status": data.get("status")
            }
        else:
            return {"success": False, "error": response.text}
    except Exception as e:
        log_message(f"Error initiating STK Push: {str(e)}")
        return {"success": False, "error": str(e)}

@app.route("/request", methods=["POST"])
def request_payment():
    """
    NodeMCU initiates payment here.
    Expected: {"phone": "0712345678", "amount": 100}
    """
    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "Invalid JSON"}), 400

        phone = data.get("phone", "").strip()
        amount = data.get("amount")

        if not phone or not amount:
            return jsonify({"error": "Missing phone or amount"}), 400

        log_message(f"Payment request: {phone}, KES {amount}")

        order_id = f"SMARTCART_{int(time.time())}"
        result = initiate_stk_push(phone, amount, order_id)

        if result["success"]:
            # Overwrite any previous entry for this phone (handles duplicate requests)
            payments[phone] = {
                "amount": amount,
                "order_id": order_id,
                "reference": result["reference"],
                "status": "QUEUED",
                "created_at": time.time(),
                "timestamp": datetime.now().isoformat()
            }

            log_message(f"STK Push sent to {phone}, Reference: {result['reference']}")

            return jsonify({
                "status": "STK_SENT",
                "orderId": order_id,
                "reference": result["reference"],
                "message": "STK push sent to customer phone"
            }), 201
        else:
            log_message(f"STK Push failed: {result['error']}")
            return jsonify({"status": "FAILED", "error": result["error"]}), 500

    except Exception as e:
        log_message(f"Request error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route("/status/<phone>", methods=["GET"])
def get_status(phone):
    """
    NodeMCU polls here. Returns CONFIRMED, FAILED, QUEUED, or PENDING.
    404 is avoided — returns FAILED with 200 so NodeMCU can exit cleanly.
    """
    try:
        expire_stale_payments()

        phone = phone.strip()

        if phone not in payments:
            # Return FAILED with 200 so NodeMCU checkPaymentStatus() can read and exit
            return jsonify({"status": "FAILED", "message": "No payment found for this phone"}), 200

        payment = payments[phone]
        return jsonify({
            "status":    payment["status"],
            "amount":    payment["amount"],
            "orderId":   payment["order_id"],
            "reference": payment["reference"],
            "phone":     phone,
            "timestamp": payment["timestamp"]
        }), 200

    except Exception as e:
        log_message(f"Status check error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route("/callback", methods=["POST", "GET"])
def payment_callback():
    """
    PayHero posts here when payment completes or fails.
    Maps PayHero statuses to CONFIRMED / FAILED for NodeMCU.
    """
    try:
        if request.method == "POST":
            data = request.get_json()
        else:
            data = request.args.to_dict()

        log_message(f"Callback received: {json.dumps(data)}")

        external_reference = data.get("external_reference")
        status = data.get("status")

        if not external_reference:
            return jsonify({"error": "Missing external_reference"}), 400

        for phone, payment in payments.items():
            if payment["order_id"] == external_reference:
                if status in ["COMPLETED", "PAID", "SUCCESS"]:
                    payment["status"] = "CONFIRMED"
                elif status in ["FAILED", "CANCELLED", "TIMEOUT"]:
                    payment["status"] = "FAILED"
                else:
                    payment["status"] = status  # pass through unknown statuses

                log_message(f"Payment {phone} updated to {payment['status']} (PayHero: {status})")
                return jsonify({"success": True, "status": payment["status"]}), 200

        log_message(f"Payment not found for order: {external_reference}")
        return jsonify({"error": "Payment not found"}), 404

    except Exception as e:
        log_message(f"Callback error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route("/health", methods=["GET"])
def health_check():
    return jsonify({
        "status": "OK",
        "timestamp": datetime.now().isoformat(),
        "provider": "payhero",
        "active_payments": len([p for p in payments.values() if p["status"] == "QUEUED"])
    }), 200

if __name__ == "__main__":
    log_message("SmartCart Server Starting...")
    log_message(f"PayHero API: {PAYHERO_API}")
    log_message(f"Channel ID: {PAYHERO_CHANNEL_ID}")
    log_message(f"Callback URL: {CALLBACK_URL}")
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)