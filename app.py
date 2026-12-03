from flask import Flask, request, render_template, jsonify, redirect, url_for, session, make_response
from datetime import datetime, timedelta
import os, csv, io, time, secrets
import stripe
from flask import abort, render_template_string
import zipfile
# from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

import firebase_admin
from firebase_admin import credentials, db

# Load environment variables
load_dotenv()

# Initialize Firebase
cert_url = os.getenv('CERT_URL')
cred = credentials.Certificate(cert_url)  # Replace with your JSON file path
firebase_admin.initialize_app(cred, {
    'databaseURL': 'https://bookiftar2025-default-rtdb.firebaseio.com/',  # Replace with your database URL
    'storageBucket': 'bookiftar2025.firebasestorage.app'
})

# Flask app setup
app = Flask(__name__, static_folder='static')
app.secret_key = os.getenv('FLASK_SECRET_KEY') or secrets.token_hex(32)
# app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL', 'sqlite:///bookings.db')
# app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# db_sql = SQLAlchemy(app)

# Mosque registry and separate administrator credentials
MOSQUES = {
    'MasjidBilal': dict(name='Islamic Center of Hays County', short='Masjid Bilal', city='Kyle, Texas', theme='bilal', logo='MasjidBilal_logo.jpg'),
    'SanMarcos': dict(name='San Marcos Masjid', short='San Marcos Masjid', city='San Marcos, Texas', theme='sanmarcos', logo=None)
}

@app.context_processor
def branding():
    return dict(mosques=MOSQUES)

def admin_allowed(masjid):
    return masjid in MOSQUES and (session.get('role') == 'company' or
        (session.get('role') == 'mosque' and session.get('masjid') == masjid))

def login_token():
    if not session.get('login_csrf'):
        session['login_csrf'] = secrets.token_hex(32)
    return session['login_csrf']

def login_check(env_name):
    if not secrets.compare_digest(request.form.get('csrf',''), session.get('login_csrf') or secrets.token_hex(32)):
        abort(400)
    password = os.getenv(env_name)
    return bool(password and request.form.get('username') == 'admin' and
        secrets.compare_digest(request.form.get('password','').encode(), password.encode()))

@app.route('/company-login', methods=['GET','POST'])
def company_login():
    if request.method == 'POST':
        if login_check('COMPANY_ADMIN_PASS'):
            session.clear()
            session['role'] = 'company'
            return redirect(url_for('company_dashboard'))
        return render_template('admin_login.html', masjid=None, csrf=login_token(), error='Invalid credentials')
    return render_template('admin_login.html', masjid=None, csrf=login_token())

@app.get('/company-dashboard')
def company_dashboard():
    if session.get('role') != 'company':
        return redirect(url_for('company_login'))
    return render_template('company_dashboard.html', applications=db.reference('mosque_applications').get() or {}, configurations=db.reference('mosque_configurations').get() or {}, csrf=login_token())

# Ensure upload directory exists
UPLOAD_FOLDER = 'static/uploads'
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# Slots calculation helper
def slots_booked(date):
    ref = db.reference('bookings')
    bookings = ref.order_by_child('date').equal_to(date).get()
    total_slots = sum(booking['quantity'] for booking in bookings.values())
    return total_slots if total_slots else 0

# Routes
@app.route('/')
def home():
    return render_template('home.html')

@app.route('/select-masjid', methods=['GET'])
def select_masjid():
    masjid = request.args.get('masjid')
    if masjid not in MOSQUES:
        return redirect(url_for('home'))
    return redirect(url_for('masjid_form', masjid=masjid))

@app.route('/masjid/<masjid>')
def masjid_form(masjid):
    if masjid not in MOSQUES:
        abort(404)
    try:
        # Debugging log
        print(f"Masjid: {masjid}")
        
        # Render the form.html template, passing the masjid variable
        return render_template('form.html', masjid=masjid, stripe_enabled=STRIPE_ENABLED, mosque=MOSQUES[masjid])
    except Exception as e:
        # Log the error and return a generic error message
        print(f"Error rendering form.html for masjid: {masjid}. Error: {e}")
        return "An error occurred while rendering the form.", 500



from datetime import datetime

@app.route('/available-slots/<masjid>', methods=['GET'])
def available_slots(masjid):
    if masjid not in MOSQUES:
        abort(404)
    date = request.args.get('date')
    if not date:
        return jsonify({"status": "error", "message": "Date is required."})

    try:
        # Validate the date
        booking_date = datetime.strptime(date, "%Y-%m-%d")
        start_date = datetime(2027, 2, 8)
        end_date = datetime(2027, 3, 9)
        valid_days = [4, 5, 6]  # Friday, Saturday, Sunday

        if not (start_date <= booking_date <= end_date) or booking_date.weekday() not in valid_days:
            return jsonify({"status": "error", "message": "Selected date is not valid for this masjid."})
    except ValueError:
        return jsonify({"status": "error", "message": "Invalid date format."})

    # Fetch data from Firebase
    year = date.split('-')[0]
    ref = day_ref(masjid, date)
    data = reconcile(ref) if STRIPE_ENABLED else ref.get()

    # If the date doesn't exist, default to the daily capacity
    available_slots = SLOTS_PER_DAY
    if data:
        available_slots = max(0, SLOTS_PER_DAY - len(slot_map(data)) - sum(h['quantity'] for h in (data.get('holds') or {}).values()))

    return jsonify({"status": "success", "available_slots": available_slots})


from firebase_admin import storage
import uuid

PRICE_PER_SLOT = 250
SLOTS_PER_DAY = 20
stripe.api_key = os.getenv('STRIPE_SECRET_KEY', '')
STRIPE_PUBLIC = os.getenv('STRIPE_PUBLISHABLE_KEY', '')
STRIPE_ENABLED = stripe.api_key.startswith('sk_test_') and STRIPE_PUBLIC.startswith('pk_test_')
BOOKINGS_ROOT = 'stripe_test_bookings' if STRIPE_ENABLED else 'bookings'

def slot_map(data):
    raw = (data or {}).get('slots') or {}
    if isinstance(raw, list):
        raw = {str(i): v for i, v in enumerate(raw) if v}
    return {str(k): v for k, v in raw.items() if v}

def day_ref(masjid, date):
    return db.reference(f'{BOOKINGS_ROOT}/{masjid}/2027/{date}')

def valid_date(date):
    try:
        d = datetime.strptime(date, '%Y-%m-%d')
        return d.strftime('%Y-%m-%d') == date and datetime(2027,2,8) <= d <= datetime(2027,3,9) and d.weekday() in (4,5,6)
    except (ValueError, TypeError):
        return False

class CapacityError(Exception):
    pass

def reserve(ref, quantity, donor=None, hold=None):
    def change(data):
        data = data or {}
        slots = slot_map(data)
        holds = data.get('holds') or {}
        occupied = len(slots) + sum(h['quantity'] for h in holds.values())
        if occupied + quantity > SLOTS_PER_DAY:
            raise CapacityError()
        if hold:
            holds[hold['id']] = hold
        else:
            free = [str(i) for i in range(1, SLOTS_PER_DAY+1) if str(i) not in slots]
            for k in free[:quantity]:
                slots[k] = donor
        data.update(slots=slots, holds=holds, slots_filled=len(slots), slots_remaining=SLOTS_PER_DAY-len(slots)-sum(h['quantity'] for h in holds.values()))
        return data
    return ref.transaction(change)

def settle(checkout):
    meta = checkout.metadata.to_dict()
    date, token = meta.get('date'), meta.get('booking_id')
    masjid = meta.get('masjid', 'MasjidBilal')
    if masjid not in MOSQUES:
        raise ValueError('Invalid mosque')
    if not valid_date(date) or not token or checkout.livemode:
        raise ValueError('Invalid checkout')
    ref = day_ref(masjid, date)
    def change(data):
        data = data or {}
        holds = data.get('holds') or {}
        slots = slot_map(data)
        hold = holds.get(token)
        if not hold:
            return data
        if hold.get('session_id') not in (None, checkout.id):
            raise ValueError('Session mismatch')
        if checkout.status == 'complete' and checkout.payment_status == 'paid':
            if checkout.amount_total != hold['amount'] or checkout.currency != 'usd':
                raise ValueError('Amount mismatch')
            free = [str(i) for i in range(1,SLOTS_PER_DAY+1) if str(i) not in slots]
            if len(free) < hold['quantity']:
                raise CapacityError()
            donor = dict(hold['donor'], payment_status='Paid (test)', stripe_session=checkout.id, stripe_payment_intent=checkout.payment_intent, payment_total_cents=hold['amount'])
            for k in free[:hold['quantity']]:
                slots[k] = donor
        elif checkout.status != 'expired':
            return data
        holds.pop(token, None)
        data.update(slots=slots, holds=holds, slots_filled=len(slots), slots_remaining=SLOTS_PER_DAY-len(slots)-sum(h['quantity'] for h in holds.values()))
        return data
    ref.transaction(change)

def reconcile(ref):
    data = ref.get() or {}
    for hold in (data.get('holds') or {}).values():
        if hold.get('session_id'):
            try:
                checkout = stripe.checkout.Session.retrieve(hold['session_id'])
                if checkout.status in ('complete','expired'):
                    settle(checkout)
            except Exception:
                app.logger.warning('Stripe reservation reconciliation failed')
    return ref.get() or {}

@app.post('/stripe-webhook')
def stripe_webhook():
    secret = os.getenv('STRIPE_WEBHOOK_SECRET')
    if not STRIPE_ENABLED or not secret:
        abort(503)
    try:
        event = stripe.Webhook.construct_event(request.get_data(), request.headers.get('Stripe-Signature',''), secret)
    except (ValueError, stripe.SignatureVerificationError):
        abort(400)
    if event.type in ('checkout.session.completed','checkout.session.expired'):
        settle(event.data.object)
    return '', 200

@app.get('/stripe-return')
def stripe_return():
    if not STRIPE_ENABLED:
        abort(404)
    checkout = stripe.checkout.Session.retrieve(request.args.get('session_id',''))
    if checkout.metadata.to_dict().get('booking_id') != session.get('stripe_booking_id'):
        abort(403)
    settle(checkout)
    if checkout.payment_status == 'paid' and checkout.status == 'complete':
        return render_template('thank_you.html', masjid=checkout.metadata.to_dict().get('masjid','MasjidBilal'))
    return 'Payment not confirmed. Please contact the masjid if you need help.', 409

def start_checkout(masjid, date, quantity, donor):
    if not STRIPE_ENABLED:
        abort(503)
    base = quantity * PRICE_PER_SLOT * 100
    amount = ( (base + 30)*1000 + 970 ) // 971 if request.form.get('cover_fee') == 'yes' else base
    token = uuid.uuid4().hex
    ref = day_ref(masjid, date)
    hold = dict(id=token, quantity=quantity, amount=amount, donor=donor, created=int(time.time()))
    reserve(ref, quantity, hold=hold)
    # Release only definitively rejected requests; retain uncertain payments.
    try:
        checkout = stripe.checkout.Session.create(
            ui_mode='embedded_page', mode='payment', allowed_payment_method_types=['card'],
            line_items=[dict(price_data=dict(currency='usd', unit_amount=amount, product_data=dict(name=f'Iftar sponsorship: {quantity} slot(s), {date}')), quantity=1)],
            customer_email=donor['email'], metadata=dict(date=date, booking_id=token, masjid=masjid),
            expires_at=int(time.time())+3600,
            return_url=url_for('stripe_return', _external=True)+'?session_id={CHECKOUT_SESSION_ID}',
            idempotency_key=token)
    except stripe.StripeError as exc:
        status = getattr(exc, 'http_status', None)
        app.logger.error('Stripe checkout rejected: type=%s status=%s code=%s param=%s request_id=%s',
                         type(exc).__name__, status, getattr(exc, 'code', None),
                         getattr(exc, 'param', None), getattr(exc, 'request_id', None))
        if status in (400, 401, 402, 403, 404):
            def release(data):
                data = data or {}
                holds = data.get('holds') or {}
                current = holds.get(token)
                if current and not current.get('session_id'):
                    holds.pop(token)
                    data.update(holds=holds, slots_filled=len(slot_map(data)),
                                slots_remaining=SLOTS_PER_DAY-len(slot_map(data))-sum(h['quantity'] for h in holds.values()))
                return data
            ref.transaction(release)
        raise
    def attach_session(data):
        if data:
            data['session_id'] = checkout.id
        return data
    ref.child('holds').child(token).transaction(attach_session)
    session['stripe_booking_id'] = token
    return render_template_string("""<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="{{ url_for('static',filename='styles.css') }}"><script src="https://js.stripe.com/endive/stripe.js"></script></head><body><main class="form-container"><h1>Complete your sponsorship</h1><p>Stripe test mode. No real charge.</p><div id="checkout"></div><p id="error" role="alert"></p></main><script>
    (async()=>{try{const stripe=Stripe({{ key|tojson }});const checkout=await stripe.createEmbeddedCheckoutPage({fetchClientSecret:async()=>{{ client_secret|tojson }}});checkout.mount('#checkout');}catch(e){document.getElementById('error').textContent='Unable to load checkout. Please contact the masjid.';}})();
    </script></body></html>""", key=STRIPE_PUBLIC, client_secret=checkout.client_secret)

@app.route('/book/<masjid>', methods=['POST'])
def book(masjid):
    if masjid not in MOSQUES:
        abort(404)

    # Retrieve form data
    date = request.form['date']
    year = date.split('-')[0]
    try:
        quantity = int(request.form['quantity'])
    except (ValueError, KeyError):
        abort(400)
    if not 1 <= quantity <= SLOTS_PER_DAY:
        return jsonify({"status": "error", "message": "Select between 1 and 20 slots."})
    name = request.form['name']
    phone = request.form['phone']
    email = request.form['email'].strip()
    payment_method = request.form['payment_method']
    payment_proof = request.files.get('payment-proof')
    if masjid == 'SanMarcos' and (not STRIPE_ENABLED or payment_method != 'CreditCard'):
        abort(403)

    # Validate date (ensure it's within the allowed range and days)
    start_date = datetime(2027, 2, 8)
    end_date = datetime(2027, 3, 9)
    valid_days = [4, 5, 6]  # Friday, Saturday, Sunday

    try:
        booking_date = datetime.strptime(date, "%Y-%m-%d")
        if not (start_date <= booking_date <= end_date) or booking_date.weekday() not in valid_days:
            return jsonify({"status": "error", "message": "Selected date is not valid for this masjid."})
    except ValueError:
        return jsonify({"status": "error", "message": "Invalid date format."})

    if not valid_date(date) or payment_method not in ('CreditCard','Zelle','Venmo','Cash','Check'):
        abort(400)
    donor = dict(name=name, phone=phone, email=email, payment_method=payment_method)
    if payment_method == 'CreditCard':
        try:
            return start_checkout(masjid, date, quantity, donor)
        except CapacityError:
            return 'Not enough slots available.', 409
        except stripe.StripeError:
            app.logger.warning('Stripe checkout creation failed')
            return 'Checkout could not be started. Contact the masjid.', 503

    # Upload payment proof to Firebase Storage
    proof_url = None
    if payment_proof:
        try:
            unique_filename = f"{masjid}/{year}/{date}/{uuid.uuid4()}_{payment_proof.filename}"
            bucket = storage.bucket()
            blob = bucket.blob(unique_filename)
            blob.upload_from_file(payment_proof, content_type=payment_proof.content_type)
            # Keep new proof uploads private; admin access requires a later signed URL flow.
            proof_url = None
        except Exception as e:
            return jsonify({"status": "error", "message": f"Failed to upload payment proof: {str(e)}"})

    donor.update(payment_proof=proof_url, payment_status='Unverified')
    try:
        reserve(day_ref(masjid,date), quantity, donor=donor)
    except CapacityError:
        return 'Not enough slots available.', 409

    # Render thank you page
    return render_template('thank_you.html', masjid=masjid)

@app.route('/thank-you')
def thank_you():
    return render_template('thank_you.html')

@app.route('/admin-login/<masjid>', methods=['GET', 'POST'])
def admin_login(masjid):
    if masjid not in MOSQUES:
        abort(404)
    if request.method == 'POST':
        env = 'BILAL_ADMIN_PASS' if masjid == 'MasjidBilal' else 'SANMARCOS_ADMIN_PASS'
        if login_check(env):
            session.clear()
            session['role'] = 'mosque'
            session['masjid'] = masjid
            return redirect(url_for('admin_dashboard', masjid=masjid))
        return render_template('admin_login.html', masjid=masjid, csrf=login_token(), error='Invalid credentials')
    return render_template('admin_login.html', masjid=masjid, csrf=login_token())

@app.route('/admin-logout')
def admin_logout():
    session.clear()
    return redirect('/')

@app.route('/admin-dashboard/<masjid>', methods=['GET'])
def admin_dashboard(masjid):
    if not admin_allowed(masjid):
        return redirect(f'/admin-login/{masjid}')

    year = "2027"  # Update dynamically if needed
    ref = db.reference(f'{BOOKINGS_ROOT}/{masjid}/{year}')
    dates_data = ref.get()

    date_summary = []
    if dates_data:
        for date, data in dates_data.items():
            date_summary.append({
                "date": date,
                "slots_filled": data["slots_filled"],
                "slots_remaining": max(0, SLOTS_PER_DAY - data["slots_filled"]),
                "total_donated": data["slots_filled"] * 250
            })

    return render_template('admin_dashboard.html', masjid=masjid, date_summary=date_summary)

@app.route('/admin-dashboard/<masjid>/details', methods=['GET'])
def date_details(masjid):
    if not admin_allowed(masjid):
        return redirect(f'/admin-login/{masjid}')

    # Get the date from query parameters
    date = request.args.get('date')
    if not valid_date(date):
        return redirect(f'/admin-dashboard/{masjid}')

    # Firebase reference for the selected date
    year = date.split('-')[0]
    ref = db.reference(f'{BOOKINGS_ROOT}/{masjid}/{year}/{date}')
    data = ref.get()

    # Debugging output


    # Ensure data exists and has the correct structure
    if not data or "slots" not in data :
        return render_template(
            'date_details.html',
            masjid=masjid,
            date=date,
            donors=[],
            message="No slots booked for this date."
        )

    # Extract donor details from slots
    donors = []
    for slot_number, details in slot_map(data).items():
        if details:  # Only process booked slots
            donors.append({
                "slot": slot_number,
                "name": details.get("name", "N/A"),
                "phone": details.get("phone", "N/A"),
                "email": details.get("email", "N/A"),
                "payment_method": details.get("payment_method", "N/A"),
                "payment_status": details.get("payment_status", "Unverified"),
                "stripe_session": details.get("stripe_session", ""),
                "payment_proof": details.get("payment_proof", None)  # Link to proof if available
            })

    # Debugging output


    # Render template with donor data
    return render_template('date_details.html', masjid=masjid, date=date, donors=donors)

import csv
import zipfile
import io
from flask import send_file

@app.route('/admin-dashboard/<masjid>/export-all', methods=['GET'])
def export_all_data(masjid):
    # Ensure admin is logged in
    if not admin_allowed(masjid):
        return redirect(f'/admin-login/{masjid}')

    # Reference for all dates under the masjid
    ref = db.reference(f'{BOOKINGS_ROOT}/{masjid}/2027')
    data = ref.get()

    if not data:
        return jsonify({"status": "error", "message": "No data available for export."})

    # Prepare data for CSVs
    summary_rows = [["Date", "Slots Filled", "Slots Remaining", "Total Donated"]]
    detailed_rows = [["Date", "Slot", "Name", "Phone", "Email", "Payment Method", "Payment Proof"]]

    for date, details in data.items():
        slots_filled = details.get("slots_filled", 0)
        slots_remaining = max(0, SLOTS_PER_DAY - slots_filled)
        total_donated = slots_filled * 250  # Assuming $250 per slot

        # Add to summary CSV
        summary_rows.append([date, slots_filled, slots_remaining, total_donated])

        # Add detailed data for each slot
        if "slots" in details:
            for slot_number, slot_data in slot_map(details).items():
                if slot_data:  # Only include booked slots
                    detailed_rows.append([
                        date,
                        slot_number,
                        slot_data.get("name", "N/A"),
                        slot_data.get("phone", "N/A"),
                        slot_data.get("email", "N/A"),
                        slot_data.get("payment_method", "N/A"),
                        slot_data.get("payment_proof", "N/A")
                    ])

    # Create in-memory files for the CSVs
    summary_file = io.StringIO()
    detailed_file = io.StringIO()

    # Write CSV content
    csv.writer(summary_file).writerows(summary_rows)
    csv.writer(detailed_file).writerows(detailed_rows)

    # Create a ZIP file with both CSVs
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w") as zip_file:
        zip_file.writestr("summary.csv", summary_file.getvalue())
        zip_file.writestr("detailed.csv", detailed_file.getvalue())

    # Set ZIP buffer for download
    zip_buffer.seek(0)
    return send_file(
        zip_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{masjid}_export_all_data.zip"
    )




@app.route('/allowed-dates/<masjid>', methods=['GET'])
def allowed_dates(masjid):
    if masjid not in MOSQUES:
        abort(404)
    # Define the allowed date range and days
    start_date = datetime(2027, 2, 8)
    end_date = datetime(2027, 3, 9)
    valid_days = [4, 5, 6]  # Friday, Saturday, Sunday

    # Generate valid dates
    dates = []
    current_date = start_date
    while current_date <= end_date:
        if current_date.weekday() in valid_days:
            dates.append(current_date.strftime('%Y-%m-%d'))
        current_date += timedelta(days=1)

    return jsonify({"status": "success", "dates": dates})



# Mosque onboarding: private applications and inactive configurations.
def company_required():
    if session.get('role') != 'company':
        abort(403)

def onboarding_csrf():
    if not secrets.compare_digest(request.form.get('csrf',''), session.get('login_csrf') or secrets.token_hex(32)):
        abort(400)

def mosque_application():
    fields = ('name','address','city','state','zip','country','website','representative','position','email','phone','theme','notes')
    data = {k: request.form.get(k,'').strip()[:1000] for k in fields}
    if not all(data[k] for k in ('name','address','city','representative','email','phone')) or '@' not in data['email']:
        abort(400)
    try:
        data['price'] = int(request.form.get('price','250'))
        data['capacity'] = int(request.form.get('capacity','20'))
        if not 1 <= data['price'] <= 100000 or not 1 <= data['capacity'] <= 500:
            abort(400)
        data['start'] = request.form.get('start','2027-02-08')
        data['end'] = request.form.get('end','2027-03-09')
        start, end = [datetime.strptime(data[k],'%Y-%m-%d') for k in ('start','end')]
        if start > end or (end-start).days > 366:
            abort(400)
        data['days'] = [int(x) for x in request.form.getlist('days')]
        if not data['days'] or any(x not in range(7) for x in data['days']):
            abort(400)
    except ValueError:
        abort(400)
    return data

@app.route('/register-mosque', methods=['GET','POST'])
def register_mosque():
    if request.method == 'GET':
        return render_template('mosque_registration.html', csrf=login_token(), company=False)
    onboarding_csrf()
    if request.form.get('authorized') != 'yes':
        abort(400)
    data = mosque_application()
    key = uuid.uuid4().hex
    uploads = []
    files = request.files.getlist('pictures')
    if len(files) > 5:
        abort(400)
    for f in files:
        if not f.filename:
            continue
        raw = f.read(5*1024*1024+1)
        if len(raw)>5*1024*1024:
            abort(413)
        if raw.startswith(b'\x89PNG\r\n\x1a\n'):
            mime = 'image/png'
        elif raw.startswith(b'\xff\xd8\xff'):
            mime = 'image/jpeg'
        else:
            abort(400)
        path = 'mosque_applications/'+key+'/'+uuid.uuid4().hex
        storage.bucket().blob(path).upload_from_string(raw,content_type=mime)
        uploads.append(path)
    data.update(status='pending', created=int(time.time()), pictures=uploads)
    db.reference('mosque_applications/'+key).set(data)
    return render_template('mosque_registration.html', submitted=True)

@app.get('/company/application/<key>/picture/<int:index>')
def application_picture(key,index):
    company_required()
    data = db.reference('mosque_applications/'+key).get() or {}
    paths = data.get('pictures') or []
    if not 0 <= index < len(paths):
        abort(404)
    blob = storage.bucket().blob(paths[index])
    blob.reload()
    return send_file(io.BytesIO(blob.download_as_bytes()),mimetype=blob.content_type,as_attachment=True,download_name='mosque-picture.'+('png' if blob.content_type=='image/png' else 'jpg'))

@app.route('/company/add-mosque', methods=['GET','POST'])
def add_mosque():
    company_required()
    if request.method == 'GET':
        return render_template('mosque_registration.html',csrf=login_token(),company=True)
    onboarding_csrf()
    data = mosque_application()
    data.update(status='inactive', payment_verified=False)
    db.reference('mosque_configurations').push(data)
    return redirect(url_for('company_dashboard'))

@app.post('/company/application/<key>/<decision>')
def review_application(key,decision):
    company_required()
    onboarding_csrf()
    if decision not in ('approve','reject'):
        abort(400)
    ref = db.reference('mosque_applications/'+key)
    data = ref.get()
    if not data or data.get('status') != 'pending':
        abort(409)
    if decision == 'approve':
        db.reference('mosque_configurations/'+key).set(dict(data,status='inactive',payment_verified=False))
    ref.update({'status':'approved' if decision=='approve' else 'rejected'})
    return redirect(url_for('company_dashboard'))

@app.route('/company/mosque/<key>/settings',methods=['GET','POST'])
def mosque_settings(key):
    company_required()
    ref = db.reference('mosque_configurations/'+key)
    data = ref.get()
    if not data:
        abort(404)
    if request.method == 'POST':
        onboarding_csrf()
        updated = mosque_application()
        ref.update(updated)
        return redirect(url_for('company_dashboard'))
    return render_template('mosque_registration.html',csrf=login_token(),company=True,data=data)

if __name__ == '__main__':
    app.run(debug=False)

