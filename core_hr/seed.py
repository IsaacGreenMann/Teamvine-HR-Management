"""Demo seed data for core_hr (runs only when the employees table is empty)."""
import logging
from datetime import date, timedelta

from decimal import Decimal, ROUND_HALF_UP

from shared.auth import decrypt_field, encrypt_field
from shared.models import db_cursor

import models

logger = logging.getLogger(__name__)

DEPARTMENTS = [
    "Executive",
    "Human Resources",
    "Engineering",
    "Marketing",
    "Sales",
    "Finance",
]

# (title, department, level, headcount_budget)
POSITIONS = [
    ("CEO", "Executive", "C-Level", 1),
    ("HR Manager", "Human Resources", "Manager", 1),
    ("HR Specialist", "Human Resources", "Mid", 3),
    ("Engineering Manager", "Engineering", "Manager", 1),
    ("Senior Software Engineer", "Engineering", "Senior", 5),
    ("Software Engineer", "Engineering", "Mid", 8),
    ("QA Engineer", "Engineering", "Mid", 3),
    ("Marketing Manager", "Marketing", "Manager", 1),
    ("Marketing Specialist", "Marketing", "Mid", 3),
    ("Content Writer", "Marketing", "Junior", 2),
    ("Sales Manager", "Sales", "Manager", 1),
    ("Sales Representative", "Sales", "Junior", 5),
    ("Finance Manager", "Finance", "Manager", 1),
    ("Accountant", "Finance", "Mid", 3),
]

# first, last, email, dept, position, manager_email, salary, hire_date, type
EMPLOYEES = [
    ("Ayse", "Yilmaz", "ayse.yilmaz@teamvine.com", "Executive", "CEO", None, 150000, "2018-01-15", "full_time"),
    ("Mehmet", "Demir", "mehmet.demir@teamvine.com", "Human Resources", "HR Manager", "ayse.yilmaz@teamvine.com", 70000, "2019-03-01", "full_time"),
    ("Zeynep", "Kaya", "zeynep.kaya@teamvine.com", "Human Resources", "HR Specialist", "mehmet.demir@teamvine.com", 40000, "2021-06-10", "full_time"),
    ("Can", "Ozturk", "can.ozturk@teamvine.com", "Engineering", "Engineering Manager", "ayse.yilmaz@teamvine.com", 95000, "2019-09-01", "full_time"),
    ("Elif", "Arslan", "elif.arslan@teamvine.com", "Engineering", "Senior Software Engineer", "can.ozturk@teamvine.com", 80000, "2020-02-17", "full_time"),
    ("Burak", "Celik", "burak.celik@teamvine.com", "Engineering", "Software Engineer", "can.ozturk@teamvine.com", 55000, "2022-01-10", "full_time"),
    ("Selin", "Aydin", "selin.aydin@teamvine.com", "Engineering", "Software Engineer", "can.ozturk@teamvine.com", 52000, "2022-08-22", "full_time"),
    ("Emre", "Sahin", "emre.sahin@teamvine.com", "Engineering", "Software Engineer", "can.ozturk@teamvine.com", 30000, "2023-05-02", "part_time"),
    ("Deniz", "Koc", "deniz.koc@teamvine.com", "Sales", "Sales Manager", "ayse.yilmaz@teamvine.com", 75000, "2019-11-04", "full_time"),
    ("Ahmet", "Polat", "ahmet.polat@teamvine.com", "Sales", "Sales Representative", "deniz.koc@teamvine.com", 38000, "2022-03-14", "full_time"),
    ("Merve", "Gunes", "merve.gunes@teamvine.com", "Finance", "Finance Manager", "ayse.yilmaz@teamvine.com", 78000, "2018-10-01", "full_time"),
    ("Kerem", "Tas", "kerem.tas@teamvine.com", "Finance", "Accountant", "merve.gunes@teamvine.com", 45000, "2023-01-09", "contract"),
    ("Fatma", "Yildiz", "fatma.yildiz@teamvine.com", "Marketing", "Marketing Manager", "ayse.yilmaz@teamvine.com", 72000, "2020-04-01", "full_time"),
    ("Onur", "Acar", "onur.acar@teamvine.com", "Marketing", "Marketing Specialist", "fatma.yildiz@teamvine.com", 42000, "2021-09-15", "full_time"),
    ("Gizem", "Kurt", "gizem.kurt@teamvine.com", "Marketing", "Content Writer", "fatma.yildiz@teamvine.com", 35000, "2023-02-20", "full_time"),
    ("Hakan", "Erdem", "hakan.erdem@teamvine.com", "Engineering", "Senior Software Engineer", "can.ozturk@teamvine.com", 82000, "2019-07-12", "full_time"),
    ("Pinar", "Ozkan", "pinar.ozkan@teamvine.com", "Engineering", "QA Engineer", "can.ozturk@teamvine.com", 48000, "2021-11-08", "full_time"),
    ("Tolga", "Aksoy", "tolga.aksoy@teamvine.com", "Engineering", "Software Engineer", "can.ozturk@teamvine.com", 50000, "2023-03-15", "full_time"),
    ("Seda", "Mutlu", "seda.mutlu@teamvine.com", "Human Resources", "HR Specialist", "mehmet.demir@teamvine.com", 38000, "2022-05-01", "full_time"),
    ("Baris", "Cetin", "baris.cetin@teamvine.com", "Sales", "Sales Representative", "deniz.koc@teamvine.com", 36000, "2023-06-01", "full_time"),
    ("Irem", "Dogan", "irem.dogan@teamvine.com", "Finance", "Accountant", "merve.gunes@teamvine.com", 43000, "2022-09-12", "full_time"),
    ("Yusuf", "Aslan", "yusuf.aslan@teamvine.com", "Engineering", "QA Engineer", "can.ozturk@teamvine.com", 46000, "2022-12-01", "full_time"),
    ("Ceren", "Yalcin", "ceren.yalcin@teamvine.com", "Marketing", "Marketing Specialist", "fatma.yildiz@teamvine.com", 40000, "2023-04-10", "full_time"),
    ("Omer", "Korkmaz", "omer.korkmaz@teamvine.com", "Sales", "Sales Representative", "deniz.koc@teamvine.com", 37000, "2021-08-20", "full_time"),
    ("Nil", "Bayrak", "nil.bayrak@teamvine.com", "Engineering", "Software Engineer", "can.ozturk@teamvine.com", 54000, "2020-11-03", "full_time"),
]

BENEFITS = [
    ("Private Health Insurance", "Complementary private health coverage", "health", 1500.0),
    ("Meal Card", "Monthly meal allowance card", "allowance", 2500.0),
    ("Transportation", "Commute allowance", "allowance", 800.0),
    ("Gym Membership", "Partner gym network access", "wellness", 600.0),
    ("Private Pension (BES)", "Employer-matched pension plan", "retirement", 1200.0),
]

DEFAULT_ENTITLEMENTS = {"annual": 20, "sick": 10, "personal": 5}


def seed_if_empty():
    """Populate demo data if there are no employees. Returns True if seeded."""
    with db_cursor(models.DB_PATH) as cur:
        if cur.execute("SELECT COUNT(*) FROM employees").fetchone()[0] > 0:
            return False

        dept_ids = {}
        for name in DEPARTMENTS:
            cur.execute("INSERT INTO departments (name) VALUES (?)", (name,))
            dept_ids[name] = cur.lastrowid
        for name in DEPARTMENTS[1:]:
            cur.execute(
                "UPDATE departments SET parent_id=? WHERE id=?",
                (dept_ids["Executive"], dept_ids[name]),
            )

        pos_ids = {}
        for title, dept, level, budget in POSITIONS:
            cur.execute(
                "INSERT INTO positions (title, department_id, level, headcount_budget) VALUES (?,?,?,?)",
                (title, dept_ids[dept], level, budget),
            )
            pos_ids[title] = cur.lastrowid

        emp_ids = {}
        year = date.today().year
        for i, (fn, ln, email, dept, pos, mgr, salary, hired, etype) in enumerate(EMPLOYEES, start=1):
            cur.execute(
                """INSERT INTO employees (first_name,last_name,email,phone,date_of_birth,
                       national_id_encrypted,address,hire_date,employment_type,
                       department_id,position_id,manager_id,status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'active')""",
                (
                    fn,
                    ln,
                    email,
                    f"+90 555 000 {1000 + i}",
                    f"{1985 + i % 12}-0{1 + i % 9}-1{i % 10}",
                    encrypt_field(f"{10000000000 + i * 1111111}"),
                    "Ankara, Turkiye",
                    hired,
                    etype,
                    dept_ids[dept],
                    pos_ids[pos],
                    emp_ids.get(mgr),
                ),
            )
            eid = cur.lastrowid
            emp_ids[email] = eid
            cur.execute(
                """INSERT INTO contracts (employee_id, contract_type, start_date, salary_encrypted,
                                          currency, benefits_package)
                   VALUES (?,?,?,?, 'TRY', 'standard')""",
                (
                    eid,
                    "fixed_term" if etype == "contract" else "permanent",
                    hired,
                    encrypt_field(str(salary)),
                ),
            )
            cur.execute(
                """INSERT INTO job_history (employee_id, position_id, department_id, title,
                                            start_date, change_reason)
                   VALUES (?,?,?,?,?, 'hired')""",
                (eid, pos_ids[pos], dept_ids[dept], pos, hired),
            )
            for lt, days in DEFAULT_ENTITLEMENTS.items():
                used = 2.0 if i % 4 == 0 and lt == "annual" else 0.0
                cur.execute(
                    "INSERT INTO leave_balances (employee_id, leave_type, year, entitled_days, used_days) VALUES (?,?,?,?,?)",
                    (eid, lt, year, days, used),
                )

        heads = {
            "Executive": "ayse.yilmaz@teamvine.com",
            "Human Resources": "mehmet.demir@teamvine.com",
            "Engineering": "can.ozturk@teamvine.com",
            "Marketing": "fatma.yildiz@teamvine.com",
            "Sales": "deniz.koc@teamvine.com",
            "Finance": "merve.gunes@teamvine.com",
        }
        for dept, email in heads.items():
            cur.execute(
                "UPDATE departments SET head_id=? WHERE id=?",
                (emp_ids[email], dept_ids[dept]),
            )

        ben_ids = []
        for name, desc, cat, cost in BENEFITS:
            cur.execute(
                "INSERT INTO benefits (name, description, category, monthly_cost) VALUES (?,?,?,?)",
                (name, desc, cat, cost),
            )
            ben_ids.append(cur.lastrowid)
        for eid in emp_ids.values():
            for bid in ben_ids[:3]:
                cur.execute(
                    "INSERT INTO employee_benefits (employee_id, benefit_id) VALUES (?,?)",
                    (eid, bid),
                )

        d, added = date.today(), 0
        days = []
        while added < 5:
            d -= timedelta(days=1)
            if d.weekday() < 5:
                days.append(d)
                added += 1
        for eid in emp_ids.values():
            for k, day in enumerate(days):
                status = "remote" if k == 2 else ("late" if k == 4 and eid % 5 == 0 else "present")
                cur.execute(
                    "INSERT INTO attendance (employee_id, date, check_in, check_out, status) VALUES (?,?,?,?,?)",
                    (eid, day.isoformat(), "09:00" if status != "late" else "09:45", "18:00", status),
                )

        cur.execute(
            "INSERT INTO qualifications (employee_id, type, title, institution, issue_date) VALUES (?,?,?,?,?)",
            (
                emp_ids["elif.arslan@teamvine.com"],
                "certification",
                "AWS Solutions Architect",
                "Amazon Web Services",
                "2022-05-01",
            ),
        )
        cur.execute(
            "INSERT INTO qualifications (employee_id, type, title, institution, issue_date) VALUES (?,?,?,?,?)",
            (
                emp_ids["mehmet.demir@teamvine.com"],
                "degree",
                "MSc Human Resource Management",
                "Bilkent University",
                "2015-06-30",
            ),
        )
        cur.execute(
            "INSERT INTO qualifications (employee_id, type, title, institution, issue_date) VALUES (?,?,?,?,?)",
            (
                emp_ids["hakan.erdem@teamvine.com"],
                "skill",
                "Python",
                "Internal",
                "2020-01-01",
            ),
        )

        # Mix of leave requests
        start = date.today() + timedelta(days=14)
        while start.weekday() >= 5:
            start += timedelta(days=1)
        cur.execute(
            """INSERT INTO leave_requests (employee_id, leave_type, start_date, end_date, days, reason, status)
               VALUES (?, 'annual', ?, ?, 3, 'Family trip', 'pending')""",
            (
                emp_ids["burak.celik@teamvine.com"],
                start.isoformat(),
                (start + timedelta(days=2)).isoformat(),
            ),
        )
        past_start = date.today() - timedelta(days=30)
        cur.execute(
            """INSERT INTO leave_requests (employee_id, leave_type, start_date, end_date, days, reason,
                   status, decided_by, decided_at, decision_comment)
               VALUES (?, 'sick', ?, ?, 2, 'Flu', 'approved', ?, ?, 'Get well soon')""",
            (
                emp_ids["selin.aydin@teamvine.com"],
                past_start.isoformat(),
                (past_start + timedelta(days=1)).isoformat(),
                emp_ids["can.ozturk@teamvine.com"],
                past_start.isoformat(),
            ),
        )
        cur.execute(
            """INSERT INTO leave_requests (employee_id, leave_type, start_date, end_date, days, reason,
                   status, decided_by, decided_at, decision_comment)
               VALUES (?, 'annual', ?, ?, 5, 'Long vacation', 'rejected', ?, ?, 'Peak project period')""",
            (
                emp_ids["ahmet.polat@teamvine.com"],
                (date.today() + timedelta(days=7)).isoformat(),
                (date.today() + timedelta(days=11)).isoformat(),
                emp_ids["deniz.koc@teamvine.com"],
                date.today().isoformat(),
            ),
        )

        # Sample documents
        cur.execute(
            "INSERT INTO documents (employee_id, doc_type, title, file_path, uploaded_by) VALUES (?,?,?,?,?)",
            (emp_ids["burak.celik@teamvine.com"], "contract", "Employment Contract 2022", "/docs/burak_contract.pdf", "hr"),
        )

    logger.info("core_hr seeded with %d employees", len(EMPLOYEES))
    ensure_demo_payroll()
    return True


def _money(value):
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def ensure_demo_payroll():
    """Insert a completed previous-month payroll when no run exists yet."""
    with db_cursor(models.DB_PATH) as cur:
        if cur.execute("SELECT COUNT(*) FROM payroll_runs").fetchone()[0] > 0:
            return False
        employees = cur.execute(
            "SELECT id FROM employees WHERE status IN ('active','on_leave') ORDER BY id"
        ).fetchall()
        if not employees:
            return False

        period_end = date.today().replace(day=1) - timedelta(days=1)
        period_start = period_end.replace(day=1)
        run_key = period_start.strftime("%Y-%m")
        cur.execute(
            """INSERT INTO payroll_runs
               (run_key, period_start, period_end, status, initiated_by, started_at, completed_at)
               VALUES (?,?,?, 'completed', 'seed', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (run_key, period_start.isoformat(), period_end.isoformat()),
        )
        run_id = cur.lastrowid
        total_gross = total_net = Decimal("0")
        count = 0
        for emp in employees:
            eid = emp["id"]
            contract = cur.execute(
                """SELECT * FROM contracts WHERE employee_id=? AND start_date<=?
                   AND (end_date IS NULL OR end_date>=?)
                   ORDER BY start_date DESC, id DESC LIMIT 1""",
                (eid, period_end.isoformat(), period_start.isoformat()),
            ).fetchone()
            if not contract:
                continue
            gross = _money(decrypt_field(contract["salary_encrypted"]))
            tax = _money(gross * Decimal("0.15"))
            social = _money(gross * Decimal("0.14"))
            net = gross - tax - social
            iban = "TR33" + "00062" + "0" + f"{eid:016d}"
            cur.execute(
                """INSERT INTO payslips (payroll_run_id, employee_id, gross_salary, tax,
                                         social_security, bonus, net_salary, currency, iban_encrypted)
                   VALUES (?,?,?,?,?,0,?,?,?)""",
                (run_id, eid, float(gross), float(tax), float(social), float(net),
                 contract["currency"] or "TRY", encrypt_field(iban)),
            )
            total_gross += gross
            total_net += net
            count += 1
        cur.execute(
            """UPDATE payroll_runs SET employee_count=?, total_gross=?, total_net=? WHERE id=?""",
            (count, float(total_gross), float(total_net), run_id),
        )
    logger.info("core_hr demo payroll %s created with %d payslips", run_key, count)
    return True
