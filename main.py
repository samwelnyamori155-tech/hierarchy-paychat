from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx, base64, json, time, os
from datetime import datetime

app = FastAPI(title="Hierarchy Labbs Pay-to-Chat")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── ENV VARIABLES (set these in Render dashboard) ──────────────
MPESA_CONSUMER_KEY    = os.getenv("MPESA_CONSUMER_KEY", "")
MPESA_CONSUMER_SECRET = os.getenv("MPESA_CONSUMER_SECRET", "")
MPESA_SHORTCODE       = os.getenv("MPESA_SHORTCODE", "174379")        # Sandbox default
MPESA_PASSKEY         = os.getenv("MPESA_PASSKEY", "")
MPESA_CALLBACK_URL    = os.getenv("MPESA_CALLBACK_URL", "")           # your Render URL + /mpesa/callback
STRIPE_SECRET_KEY     = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_SUCCESS_URL    = os.getenv("STRIPE_SUCCESS_URL", "")           # your Netlify URL + ?payment=success
STRIPE_CANCEL_URL     = os.getenv("STRIPE_CANCEL_URL", "")            # your Netlify URL
YOUR_WHATSAPP         = os.getenv("YOUR_WHATSAPP", "254700000000")    # your number
TELEGRAM_BOT_TOKEN    = os.getenv("TELEGRAM_BOT_TOKEN", "")           # optional: notify yourself
TELEGRAM_CHAT_ID      = os.getenv("TELEGRAM_CHAT_ID", "")             # your Telegram ID

# ── IN-MEMORY PAYMENT STORE (use Redis/DB in production) ───────
payment_store = {}   # { checkout_request_id: { status, name, phone, amount } }

# ══════════════════════════════════════════════════════════════
# MODELS
# ══════════════════════════════════════════════════════════════
class MpesaRequest(BaseModel):
    name: str
    phone: str
    amount: int = 500

class CardRequest(BaseModel):
    name: str
    email: str
    amount: int = 500

# ══════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════
async def get_mpesa_token() -> str:
    creds = base64.b64encode(f"{MPESA_CONSUMER_KEY}:{MPESA_CONSUMER_SECRET}".encode()).decode()
    async with httpx.AsyncClient() as client:
        r = await client.get(
            "https://sandbox.safaricom.co.ke/oauth/v1/generate?grant_type=client_credentials",
            headers={"Authorization": f"Basic {creds}"}
        )
    return r.json()["access_token"]

def mpesa_password() -> tuple[str, str]:
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    raw = f"{MPESA_SHORTCODE}{MPESA_PASSKEY}{timestamp}"
    password = base64.b64encode(raw.encode()).decode()
    return password, timestamp

async def notify_telegram(message: str):
    """Send yourself a Telegram notification when someone pays."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        async with httpx.AsyncClient() as client:
            await client.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"}
            )
    except Exception:
        pass

# ══════════════════════════════════════════════════════════════
# ROUTES
# ══════════════════════════════════════════════════════════════

@app.get("/")
def root():
    return {"status": "Hierarchy Labbs Pay-to-Chat API is running 🚀"}


# ── M-PESA STK PUSH ────────────────────────────────────────────
@app.post("/pay/mpesa")
async def pay_mpesa(req: MpesaRequest):
    try:
        token = await get_mpesa_token()
        password, timestamp = mpesa_password()

        payload = {
            "BusinessShortCode": MPESA_SHORTCODE,
            "Password": password,
            "Timestamp": timestamp,
            "TransactionType": "CustomerPayBillOnline",
            "Amount": req.amount,
            "PartyA": req.phone,
            "PartyB": MPESA_SHORTCODE,
            "PhoneNumber": req.phone,
            "CallBackURL": MPESA_CALLBACK_URL,
            "AccountReference": f"HierarchyLabbs-{req.name[:10]}",
            "TransactionDesc": "Consultation Session"
        }

        async with httpx.AsyncClient() as client:
            r = await client.post(
                "https://sandbox.safaricom.co.ke/mpesa/stkpush/v1/processrequest",
                json=payload,
                headers={"Authorization": f"Bearer {token}"}
            )
        data = r.json()

        if data.get("ResponseCode") == "0":
            checkout_id = data["CheckoutRequestID"]
            payment_store[checkout_id] = {
                "status": "pending",
                "name": req.name,
                "phone": req.phone,
                "amount": req.amount,
                "created_at": time.time()
            }
            return {"success": True, "checkout_request_id": checkout_id}
        else:
            return {"success": False, "message": data.get("errorMessage", "STK push failed")}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── MPESA CALLBACK (Safaricom calls this after payment) ────────
@app.post("/mpesa/callback")
async def mpesa_callback(request: Request):
    body = await request.json()
    try:
        stk = body["Body"]["stkCallback"]
        checkout_id = stk["CheckoutRequestID"]
        result_code  = stk["ResultCode"]

        if checkout_id in payment_store:
            if result_code == 0:
                payment_store[checkout_id]["status"] = "paid"
                info = payment_store[checkout_id]
                await notify_telegram(
                    f"💰 <b>New Payment Received!</b>\n"
                    f"Name: {info['name']}\n"
                    f"Phone: {info['phone']}\n"
                    f"Amount: KES {info['amount']}\n"
                    f"Method: M-Pesa\n"
                    f"Session: {checkout_id}"
                )
            else:
                payment_store[checkout_id]["status"] = "failed"
    except Exception:
        pass
    return {"ResultCode": 0, "ResultDesc": "Accepted"}


# ── POLL PAYMENT STATUS ─────────────────────────────────────────
@app.get("/pay/status/{checkout_id}")
def payment_status(checkout_id: str):
    info = payment_store.get(checkout_id)
    if not info:
        return {"status": "not_found"}
    return {"status": info["status"]}


# ── STRIPE CHECKOUT ─────────────────────────────────────────────
@app.post("/pay/card")
async def pay_card(req: CardRequest):
    try:
        import stripe
        stripe.api_key = STRIPE_SECRET_KEY

        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            line_items=[{
                "price_data": {
                    "currency": "kes",
                    "product_data": {
                        "name": "Consultation Session — CEO Hierarchy Labbs",
                        "description": "Direct WhatsApp chat access"
                    },
                    "unit_amount": req.amount * 100,  # Stripe uses cents
                },
                "quantity": 1,
            }],
            mode="payment",
            customer_email=req.email,
            success_url=f"{STRIPE_SUCCESS_URL}?payment=success&name={req.name}&session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=STRIPE_CANCEL_URL,
            metadata={"customer_name": req.name, "customer_email": req.email}
        )
        return {"checkout_url": session.url}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── STRIPE WEBHOOK (Stripe calls this after card payment) ───────
@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    try:
        import stripe
        stripe.api_key = STRIPE_SECRET_KEY
        webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET", "")
        event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)

        if event["type"] == "checkout.session.completed":
            session = event["data"]["object"]
            name  = session.get("metadata", {}).get("customer_name", "Customer")
            email = session.get("customer_email", "")
            amount = session.get("amount_total", 0) // 100
            await notify_telegram(
                f"💳 <b>Card Payment Received!</b>\n"
                f"Name: {name}\n"
                f"Email: {email}\n"
                f"Amount: KES {amount}\n"
                f"Method: Stripe Card"
            )
    except Exception:
        pass
    return {"status": "ok"}
