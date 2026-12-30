import os
from flask import Flask, jsonify, render_template, request
import psycopg2
from psycopg2.extras import RealDictCursor

app = Flask(__name__)

# Update these to match your local PostgreSQL credentials
DB_CONFIG = {
    "dbname": os.environ.get("DB_NAME", "hospital_db"),
    "user": os.environ.get("DB_USER", "postgres"),
    "password": os.environ.get("DB_PASSWORD", "79Users"),
    "host": os.environ.get("DB_HOST", "localhost"),
    "port": os.environ.get("DB_PORT", "5432"),
}


def get_conn():
    return psycopg2.connect(**DB_CONFIG, cursor_factory=RealDictCursor)


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/api/dashboard")
def dashboard():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT
                (SELECT COUNT(*) FROM patients) AS total_patients,
                (SELECT COUNT(*) FROM doctors) AS total_doctors,
                (SELECT COUNT(*) FROM appointments WHERE status = 'Scheduled') AS scheduled_appointments,
                (SELECT COALESCE(SUM(outstanding_balance), 0) FROM bills) AS total_outstanding,
                (SELECT COALESCE(SUM(amount), 0) FROM payments) AS total_collected;
        """)
        stats = cur.fetchone()

        cur.execute("""
            SELECT dep.department_name,
                   COUNT(b.bill_id) AS total_bills,
                   COALESCE(SUM(b.amount_paid), 0) AS collected_ghs,
                   COALESCE(SUM(b.outstanding_balance), 0) AS outstanding_ghs
            FROM departments dep
            JOIN doctors d ON dep.department_id = d.department_id
            JOIN appointments a ON d.doctor_id = a.doctor_id
            JOIN consultations c ON a.appointment_id = c.appointment_id
            JOIN bills b ON c.consultation_id = b.consultation_id
            GROUP BY dep.department_name
            ORDER BY collected_ghs DESC;
        """)
        dept_revenue = cur.fetchall()

    return jsonify({"stats": stats, "dept_revenue": dept_revenue})


@app.route("/api/doctors")
def list_doctors():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT d.doctor_id, d.license_number, d.first_name, d.last_name,
                   d.specialization, dep.department_name
            FROM doctors d
            JOIN departments dep ON d.department_id = dep.department_id
            ORDER BY d.first_name, d.last_name;
        """)
        return jsonify(cur.fetchall())


@app.route("/api/patients", methods=["GET", "POST"])
def patients():
    if request.method == "GET":
        q = request.args.get("q", "").strip()
        with get_conn() as conn, conn.cursor() as cur:
            if q:
                like = f"%{q}%"
                cur.execute("""
                    SELECT patient_id, hospital_number, first_name, last_name,
                           date_of_birth, gender, phone, email, address
                    FROM patients
                    WHERE hospital_number ILIKE %s
                       OR first_name ILIKE %s
                       OR last_name ILIKE %s
                       OR phone ILIKE %s
                    ORDER BY patient_id DESC
                    LIMIT 50;
                """, (like, like, like, like))
            else:
                cur.execute("""
                    SELECT patient_id, hospital_number, first_name, last_name,
                           date_of_birth, gender, phone, email, address
                    FROM patients
                    ORDER BY patient_id DESC
                    LIMIT 50;
                """)
            return jsonify(cur.fetchall())

    data = request.get_json()
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO patients
                    (hospital_number, first_name, last_name, date_of_birth, gender, phone, email, address)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING patient_id, hospital_number, first_name, last_name;
            """, (
                data["hospital_number"],
                data["first_name"],
                data["last_name"],
                data["date_of_birth"],
                data["gender"],
                data["phone"],
                data.get("email") or None,
                data.get("address") or None,
            ))
            created = cur.fetchone()
            conn.commit()
            return jsonify({"ok": True, "patient": created}), 201
    except psycopg2.IntegrityError as e:
        return jsonify({"ok": False, "error": f"Duplicate or invalid patient record: {e.pgerror}"}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/appointments", methods=["GET", "POST"])
def appointments():
    if request.method == "GET":
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT a.appointment_id, a.appointment_date, a.reason, a.status,
                       p.hospital_number, p.first_name || ' ' || p.last_name AS patient_name,
                       d.first_name || ' ' || d.last_name AS doctor_name,
                       dep.department_name
                FROM appointments a
                JOIN patients p ON a.patient_id = p.patient_id
                JOIN doctors d ON a.doctor_id = d.doctor_id
                JOIN departments dep ON d.department_id = dep.department_id
                ORDER BY a.appointment_date DESC
                LIMIT 50;
            """)
            return jsonify(cur.fetchall())

    data = request.get_json()
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO appointments (patient_id, doctor_id, appointment_date, reason, status)
                VALUES (%s, %s, %s, %s, 'Scheduled')
                RETURNING appointment_id, status;
            """, (data["patient_id"], data["doctor_id"], data["appointment_date"], data.get("reason", "")))
            created = cur.fetchone()
            conn.commit()
            return jsonify({"ok": True, "appointment": created}), 201
    except psycopg2.IntegrityError:
        return jsonify({"ok": False, "error": "Slot conflict or invalid patient/doctor ID."}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/bills")
def list_bills():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT b.bill_id, b.total_amount, b.amount_paid, b.outstanding_balance,
                   b.status, b.issued_at,
                   p.hospital_number, p.first_name || ' ' || p.last_name AS patient_name
            FROM bills b
            JOIN consultations c ON b.consultation_id = c.consultation_id
            JOIN appointments a ON c.appointment_id = a.appointment_id
            JOIN patients p ON a.patient_id = p.patient_id
            WHERE b.outstanding_balance > 0
            ORDER BY b.bill_id ASC
            LIMIT 50;
        """)
        return jsonify(cur.fetchall())


@app.route("/api/payments", methods=["POST"])
def process_payment():
    """Task 4: Atomic payment transaction with row-level lock (FOR UPDATE)."""
    data = request.get_json()
    bill_id = int(data["bill_id"])
    amount = float(data["amount"])
    method = data.get("payment_method", "Mobile Money")
    ref_code = data["reference_code"].strip()

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            # 1. Lock the bill row to prevent concurrent double updates
            cur.execute("""
                SELECT bill_id, total_amount, amount_paid, outstanding_balance
                FROM bills
                WHERE bill_id = %s
                FOR UPDATE;
            """, (bill_id,))
            bill = cur.fetchone()
            if not bill:
                conn.rollback()
                return jsonify({"ok": False, "error": f"Bill #{bill_id} not found."}), 404

            if amount <= 0:
                conn.rollback()
                return jsonify({"ok": False, "error": "Payment amount must be greater than 0."}), 400

            if amount > float(bill["outstanding_balance"]):
                conn.rollback()
                return jsonify({"ok": False, "error": f"Amount exceeds outstanding balance (GH₵{bill['outstanding_balance']})."}), 400

            # 2. Insert payment (UNIQUE reference_code blocks duplicates)
            cur.execute("""
                INSERT INTO payments (bill_id, amount, payment_method, reference_code)
                VALUES (%s, %s, %s, %s);
            """, (bill_id, amount, method, ref_code))

            # 3. Update bill atomically
            cur.execute("""
                UPDATE bills
                SET amount_paid = amount_paid + %s,
                    status = CASE
                        WHEN (amount_paid + %s) >= total_amount THEN 'Paid'
                        ELSE 'Partial'
                    END
                WHERE bill_id = %s
                RETURNING bill_id, total_amount, amount_paid, outstanding_balance, status;
            """, (amount, amount, bill_id))
            updated = cur.fetchone()

        conn.commit()
        return jsonify({"ok": True, "bill": updated})
    except psycopg2.IntegrityError:
        conn.rollback()
        return jsonify({"ok": False, "error": f"Duplicate payment reference '{ref_code}' rejected (transaction rolled back)."}), 409
    except Exception as e:
        conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        conn.close()


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
