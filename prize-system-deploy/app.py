import os
import io
import zipfile
import smtplib
import webbrowser
import threading
from datetime import datetime
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from functools import wraps

from flask import (
    Flask, render_template, request, jsonify,
    send_file, session, redirect, url_for
)
from werkzeug.utils import secure_filename
import pandas as pd
import qrcode

from models import db, Employee, Activity, Winner, OperationLog, generate_unique_code
from config import Config


# ---------------------------------------------------------------------------
# Email template (supports variables: {{姓名}} {{奖品名称}} {{领奖时间}} {{领奖地点}})
# ---------------------------------------------------------------------------
DEFAULT_EMAIL_TEMPLATE = """尊敬的{{姓名}}：

恭喜您获得{{奖品名称}}！

请于{{领奖时间}}至{{领奖地点}}领取您的奖品。

祝您工作愉快！

%s""" % Config.MAIL_SENDER_NAME


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------
def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    db.init_app(app)

    # Ensure upload / QR folders exist
    os.makedirs(os.path.join(app.root_path, Config.UPLOAD_FOLDER), exist_ok=True)
    os.makedirs(os.path.join(app.root_path, Config.QR_CODE_FOLDER), exist_ok=True)

    return app


app = create_app()


# ---------------------------------------------------------------------------
# Login required decorator
# ---------------------------------------------------------------------------
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'success': False, 'message': '请先登录'}), 401
            return redirect(url_for('login_page'))
        return f(*args, **kwargs)
    return decorated_function


# ---------------------------------------------------------------------------
# Helper: operation logging
# ---------------------------------------------------------------------------
def log_operation(action, detail, operator=None):
    try:
        log = OperationLog(
            action=action,
            detail=detail,
            operator=operator or session.get('username', 'admin')
        )
        db.session.add(log)
        db.session.commit()
    except Exception:
        db.session.rollback()


# ---------------------------------------------------------------------------
# Helper: generate QR code image
# ---------------------------------------------------------------------------
def generate_qr_code(activity_id, unique_code):
    """
    Generate a QR code image containing "ACT:{activity_id}:CODE:{unique_code}"
    and save to QR_CODE_FOLDER. Returns the relative path to the image file.
    """
    data = f"ACT:{activity_id}:CODE:{unique_code}"
    img = qrcode.make(data)
    filename = f"{activity_id}_{unique_code}.png"
    folder = os.path.join(app.root_path, Config.QR_CODE_FOLDER)
    os.makedirs(folder, exist_ok=True)
    filepath = os.path.join(folder, filename)
    img.save(filepath)
    return os.path.join(Config.QR_CODE_FOLDER, filename).replace('\\', '/')


# ---------------------------------------------------------------------------
# Helper: parse scan code
# ---------------------------------------------------------------------------
def parse_scan_code(code):
    """Parse a scanned code string. Expected format: ACT:<id>:CODE:<code>"""
    parts = {}
    try:
        segments = code.split(':')
        for i, seg in enumerate(segments):
            if seg == 'ACT' and i + 1 < len(segments):
                parts['activity_id'] = int(segments[i + 1])
            elif seg == 'CODE' and i + 1 < len(segments):
                parts['unique_code'] = segments[i + 1]
    except (ValueError, IndexError):
        return None
    if 'activity_id' in parts and 'unique_code' in parts:
        return parts
    # Try alternative format: just the unique code
    return {'unique_code': code.strip()}


# ---------------------------------------------------------------------------
# Helper: render email content
# ---------------------------------------------------------------------------
def render_email_content(winner, activity):
    """Replace template variables in email content with actual values."""
    content = DEFAULT_EMAIL_TEMPLATE
    content = content.replace('{{姓名}}', winner.name)
    content = content.replace('{{奖品名称}}', winner.prize_name)
    content = content.replace('{{领奖时间}}', activity.pickup_time or '另行通知')
    content = content.replace('{{领奖地点}}', activity.location or '另行通知')
    return content


# ===========================================================================
# PAGE ROUTES
# ===========================================================================

@app.route('/')
@login_required
def index():
    """Homepage / dashboard."""
    return render_template('index.html')


@app.route('/login')
def login_page():
    """Login page."""
    return render_template('login.html')


@app.route('/employees')
@login_required
def employees_page():
    """Employees management page."""
    return render_template('employees.html')


@app.route('/activities')
@login_required
def activities_page():
    """Activities management page."""
    return render_template('activities.html')


@app.route('/activity/<int:id>')
@login_required
def activity_detail_page(id):
    """Activity detail page."""
    return render_template('activity_detail.html')


@app.route('/winners/<int:id>')
@login_required
def winners_page(id):
    """Winners management page for a specific activity."""
    return render_template('winners.html')


@app.route('/qr_codes/<int:id>')
@login_required
def qr_codes_page(id):
    """QR codes page for an activity."""
    return render_template('qr_codes.html')


@app.route('/email/<int:id>')
@login_required
def email_page(id):
    """Email sending page for an activity."""
    return render_template('email.html')


@app.route('/scan')
@login_required
def scan_page():
    """Scan (pickup verification) page."""
    return render_template('scan.html')


@app.route('/logs')
@login_required
def logs_page():
    """Operation logs page."""
    return render_template('logs.html')


# ===========================================================================
# LOGIN API
# ===========================================================================

@app.route('/api/login', methods=['POST'])
def api_login():
    """Authenticate admin user."""
    data = request.get_json() or {}
    username = data.get('username', '')
    password = data.get('password', '')
    if username == Config.ADMIN_USERNAME and password == Config.ADMIN_PASSWORD:
        session['user_id'] = 1
        session['username'] = username
        return jsonify({'success': True, 'message': '登录成功'})
    return jsonify({'success': False, 'message': '用户名或密码错误'}), 401


@app.route('/api/logout', methods=['POST'])
def api_logout():
    """Log out current user."""
    session.clear()
    return jsonify({'success': True, 'message': '已退出登录'})


# ===========================================================================
# EMPLOYEE CRUD
# ===========================================================================

@app.route('/api/employees', methods=['GET'])
@login_required
def api_employees_list():
    """List all employees."""
    employees = Employee.query.order_by(Employee.id.desc()).all()
    return jsonify({'success': True, 'data': [e.to_dict() for e in employees]})


@app.route('/api/employees', methods=['POST'])
@login_required
def api_employees_create():
    """Create a single employee."""
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    email = data.get('email', '').strip()
    employee_no = data.get('employee_no', '').strip()
    department = data.get('department', '').strip()

    if not all([name, email, employee_no, department]):
        return jsonify({'success': False, 'message': '所有字段均为必填项'}), 400

    if Employee.query.filter_by(employee_no=employee_no).first():
        return jsonify({'success': False, 'message': f'工号 {employee_no} 已存在'}), 400

    employee = Employee(name=name, email=email, employee_no=employee_no, department=department)
    db.session.add(employee)
    db.session.commit()
    return jsonify({'success': True, 'message': '添加成功', 'data': employee.to_dict()})


@app.route('/api/employees/<int:id>', methods=['PUT'])
@login_required
def api_employees_update(id):
    """Update an employee."""
    employee = Employee.query.get(id)
    if not employee:
        return jsonify({'success': False, 'message': '员工不存在'}), 404

    data = request.get_json() or {}
    if 'name' in data:
        employee.name = data['name'].strip()
    if 'email' in data:
        employee.email = data['email'].strip()
    if 'employee_no' in data:
        new_no = data['employee_no'].strip()
        existing = Employee.query.filter(Employee.employee_no == new_no, Employee.id != id).first()
        if existing:
            return jsonify({'success': False, 'message': f'工号 {new_no} 已存在'}), 400
        employee.employee_no = new_no
    if 'department' in data:
        employee.department = data['department'].strip()

    employee.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({'success': True, 'message': '更新成功', 'data': employee.to_dict()})


@app.route('/api/employees/<int:id>', methods=['DELETE'])
@login_required
def api_employees_delete(id):
    """Delete an employee."""
    employee = Employee.query.get(id)
    if not employee:
        return jsonify({'success': False, 'message': '员工不存在'}), 404
    db.session.delete(employee)
    db.session.commit()
    log_operation('delete', f'删除员工: {employee.name} ({employee.employee_no})')
    return jsonify({'success': True, 'message': '删除成功'})


@app.route('/api/employees/import', methods=['POST'])
@login_required
def api_employees_import():
    """Import employees from an Excel file via pandas."""
    if 'file' not in request.files:
        return jsonify({'success': False, 'message': '请上传文件'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'message': '请选择文件'}), 400

    try:
        df = pd.read_excel(file, engine='openpyxl')
    except Exception as e:
        return jsonify({'success': False, 'message': f'读取Excel文件失败: {str(e)}'}), 400

    # Normalize column names (strip, lower) – try to match Chinese or English headers
    df.columns = [str(c).strip() for c in df.columns]
    col_map = {}
    for col in df.columns:
        cl = col.lower()
        if cl in ('name', '姓名', '员工姓名'):
            col_map['name'] = col
        elif cl in ('email', '邮箱', '电子邮件'):
            col_map['email'] = col
        elif cl in ('employee_no', '工号', '员工编号'):
            col_map['employee_no'] = col
        elif cl in ('department', '部门', '所在部门'):
            col_map['department'] = col

    required = ['name', 'email', 'employee_no', 'department']
    for r in required:
        if r not in col_map:
            return jsonify({'success': False, 'message': f'Excel缺少必要列: {r}'}), 400

    imported = 0
    skipped = 0
    errors = []

    for idx, row in df.iterrows():
        name = str(row.get(col_map['name'], '')).strip()
        email = str(row.get(col_map['email'], '')).strip()
        employee_no = str(row.get(col_map['employee_no'], '')).strip()
        department = str(row.get(col_map['department'], '')).strip()

        if not all([name, email, employee_no, department]):
            skipped += 1
            continue

        if Employee.query.filter_by(employee_no=employee_no).first():
            skipped += 1
            continue

        try:
            employee = Employee(name=name, email=email, employee_no=employee_no, department=department)
            db.session.add(employee)
            imported += 1
        except Exception as e:
            errors.append(f'行{idx + 2}: {str(e)}')

    db.session.commit()
    log_operation('import', f'导入员工: 成功 {imported}, 跳过 {skipped}')

    return jsonify({
        'success': True,
        'message': f'导入完成: 成功 {imported} 条, 跳过 {skipped} 条',
        'imported': imported,
        'skipped': skipped,
        'errors': errors
    })


@app.route('/api/employees/export', methods=['GET'])
@login_required
def api_employees_export():
    """Export all employees to an Excel file."""
    employees = Employee.query.order_by(Employee.id.asc()).all()
    data = [e.to_dict() for e in employees]
    df = pd.DataFrame(data)
    # Rename columns for readability
    column_names = {
        'id': 'ID', 'name': '姓名', 'email': '邮箱',
        'employee_no': '工号', 'department': '部门',
        'created_at': '创建时间', 'updated_at': '更新时间'
    }
    df.rename(columns=column_names, inplace=True)

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='员工列表')
    output.seek(0)

    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='employees.xlsx'
    )


# ===========================================================================
# ACTIVITY CRUD
# ===========================================================================

@app.route('/api/activities', methods=['GET'])
@login_required
def api_activities_list():
    """List all activities with stats."""
    activities = Activity.query.order_by(Activity.id.desc()).all()
    return jsonify({'success': True, 'data': [a.to_dict() for a in activities]})


@app.route('/api/activities', methods=['POST'])
@login_required
def api_activities_create():
    """Create a new activity."""
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    if not name:
        return jsonify({'success': False, 'message': '活动名称不能为空'}), 400

    activity = Activity(
        name=name,
        description=data.get('description', '').strip(),
        location=data.get('location', '').strip(),
        pickup_time=data.get('pickup_time', '').strip()
    )
    db.session.add(activity)
    db.session.commit()
    return jsonify({'success': True, 'message': '创建成功', 'data': activity.to_dict()})


@app.route('/api/activities/<int:id>', methods=['DELETE'])
@login_required
def api_activities_delete(id):
    """Delete an activity and its winners (cascade)."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404
    db.session.delete(activity)
    db.session.commit()
    log_operation('delete', f'删除活动: {activity.name} (ID: {id})')
    return jsonify({'success': True, 'message': '删除成功'})


# ===========================================================================
# WINNERS API
# ===========================================================================

@app.route('/api/winners/<int:id>', methods=['GET'])
@login_required
def api_winners_list(id):
    """List all winners for an activity."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    winners = Winner.query.filter_by(activity_id=id).order_by(Winner.id.asc()).all()
    return jsonify({'success': True, 'data': [w.to_dict() for w in winners]})


@app.route('/api/winners/<int:id>/import', methods=['POST'])
@login_required
def api_winners_import(id):
    """Import winners from Excel. Auto-match emails by employee_no and name."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    if 'file' not in request.files:
        return jsonify({'success': False, 'message': '请上传文件'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'message': '请选择文件'}), 400

    try:
        df = pd.read_excel(file, engine='openpyxl')
    except Exception as e:
        return jsonify({'success': False, 'message': f'读取Excel失败: {str(e)}'}), 400

    df.columns = [str(c).strip() for c in df.columns]

    # Map columns
    col_map = {}
    for col in df.columns:
        cl = col.lower()
        if cl in ('name', '姓名', '员工姓名'):
            col_map['name'] = col
        elif cl in ('employee_no', '工号', '员工编号'):
            col_map['employee_no'] = col
        elif cl in ('prize_name', '奖品', '奖品名称', '奖项'):
            col_map['prize_name'] = col
        elif cl in ('department', '部门'):
            col_map['department'] = col

    required = ['name', 'employee_no', 'prize_name']
    for r in required:
        if r not in col_map:
            return jsonify({'success': False, 'message': f'Excel缺少必要列: {r}'}), 400

    imported = 0
    matched = 0
    skipped = 0

    for idx, row in df.iterrows():
        name = str(row.get(col_map['name'], '')).strip()
        employee_no = str(row.get(col_map['employee_no'], '')).strip()
        prize_name = str(row.get(col_map['prize_name'], '')).strip()
        department = str(row.get(col_map.get('department', ''), '')).strip() if 'department' in col_map else ''

        if not all([name, employee_no, prize_name]):
            skipped += 1
            continue

        unique_code = generate_unique_code()

        # Auto-match email by employee_no and name
        email = None
        email_matched = False
        match_status = 'pending'

        employee = Employee.query.filter_by(employee_no=employee_no).first()
        if employee and employee.name == name:
            email = employee.email
            email_matched = True
            match_status = 'success'
            if not department:
                department = employee.department
        elif employee:
            # employee_no match but name differs
            email = employee.email
            match_status = 'manual'  # needs manual verification
            if not department:
                department = employee.department
        else:
            match_status = 'failed'

        winner = Winner(
            activity_id=id,
            name=name,
            employee_no=employee_no,
            prize_name=prize_name,
            email=email,
            department=department,
            email_matched=email_matched,
            match_status=match_status,
            unique_code=unique_code
        )

        # Generate QR code
        qr_path = generate_qr_code(activity.id, unique_code)
        winner.qr_code_path = qr_path

        db.session.add(winner)
        if email_matched:
            matched += 1
        imported += 1

    db.session.commit()
    log_operation('import', f'活动[{activity.name}]导入中奖名单: 成功 {imported}, 匹配邮箱 {matched}, 跳过 {skipped}')

    return jsonify({
        'success': True,
        'message': f'导入完成: 成功 {imported} 条, 邮箱匹配 {matched} 条, 跳过 {skipped} 条',
        'imported': imported,
        'matched': matched,
        'skipped': skipped
    })


@app.route('/api/winners/<int:id>/update_email', methods=['POST'])
@login_required
def api_winners_update_email(id):
    """Update email for a specific winner."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    data = request.get_json() or {}
    winner_id = data.get('winner_id')
    email = data.get('email', '').strip()

    if not winner_id:
        return jsonify({'success': False, 'message': '缺少 winner_id'}), 400

    winner = Winner.query.filter_by(id=winner_id, activity_id=id).first()
    if not winner:
        return jsonify({'success': False, 'message': '中奖记录不存在'}), 404

    winner.email = email
    winner.email_matched = True
    winner.match_status = 'manual'
    winner.updated_at = datetime.utcnow()
    db.session.commit()

    return jsonify({'success': True, 'message': '邮箱更新成功', 'data': winner.to_dict()})


@app.route('/api/winners/<int:id>/delete', methods=['POST'])
@login_required
def api_winners_delete(id):
    """Delete winners for an activity. Accepts 'ids' array in JSON body."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    data = request.get_json() or {}
    winner_ids = data.get('ids', [])

    if not winner_ids:
        return jsonify({'success': False, 'message': '请选择要删除的记录'}), 400

    winners = Winner.query.filter(Winner.id.in_(winner_ids), Winner.activity_id == id).all()
    count = len(winners)
    for w in winners:
        # Delete QR code file if exists
        if w.qr_code_path:
            qr_file = os.path.join(app.root_path, w.qr_code_path)
            if os.path.exists(qr_file):
                try:
                    os.remove(qr_file)
                except OSError:
                    pass
        db.session.delete(w)

    db.session.commit()
    log_operation('delete', f'活动[{activity.name}]删除中奖记录: {count} 条')

    return jsonify({'success': True, 'message': f'已删除 {count} 条记录'})


# ===========================================================================
# QR CODES API
# ===========================================================================

@app.route('/api/qr_codes/<int:id>', methods=['GET'])
@login_required
def api_qr_codes_list(id):
    """Get all QR code info for an activity's winners."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    winners = Winner.query.filter_by(activity_id=id).order_by(Winner.id.asc()).all()
    result = []
    for w in winners:
        result.append({
            'id': w.id,
            'name': w.name,
            'employee_no': w.employee_no,
            'prize_name': w.prize_name,
            'unique_code': w.unique_code,
            'qr_code_path': w.qr_code_path,
            'collected': w.collected,
        })
    return jsonify({'success': True, 'data': result})


@app.route('/api/qr_codes/<int:id>/download', methods=['GET'])
@login_required
def api_qr_codes_download(id):
    """Download all QR codes for an activity as a ZIP file."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    winners = Winner.query.filter_by(activity_id=id).all()
    if not winners:
        return jsonify({'success': False, 'message': '该活动暂无中奖记录'}), 404

    # Regenerate QR codes for winners that don't have one
    for w in winners:
        if not w.qr_code_path:
            qr_path = generate_qr_code(activity.id, w.unique_code)
            w.qr_code_path = qr_path
    db.session.commit()

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        for w in winners:
            if w.qr_code_path:
                filepath = os.path.join(app.root_path, w.qr_code_path)
                if os.path.exists(filepath):
                    arcname = f"{w.employee_no}_{w.name}_{w.prize_name}.png"
                    zf.write(filepath, arcname)

    zip_buffer.seek(0)

    return send_file(
        zip_buffer,
        mimetype='application/zip',
        as_attachment=True,
        download_name=f'qr_codes_{activity.name}_{id}.zip'
    )


# ===========================================================================
# EMAIL API
# ===========================================================================

@app.route('/api/email/<int:id>/preview', methods=['GET'])
@login_required
def api_email_preview(id):
    """Preview email content for winners of an activity."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    winners = Winner.query.filter_by(activity_id=id).all()
    previews = []
    for w in winners[:5]:  # preview first 5
        content = render_email_content(w, activity)
        previews.append({
            'winner_id': w.id,
            'name': w.name,
            'email': w.email,
            'email_sent': w.email_sent,
            'content': content
        })

    return jsonify({
        'success': True,
        'data': {
            'template': DEFAULT_EMAIL_TEMPLATE,
            'previews': previews,
            'total_winners': len(winners),
            'with_email': sum(1 for w in winners if w.email),
            'already_sent': sum(1 for w in winners if w.email_sent),
        }
    })


@app.route('/api/email/<int:id>/send', methods=['POST'])
@login_required
def api_email_send(id):
    """Send emails to winners of an activity via SMTP_SSL."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    # Check SMTP config
    if not Config.SMTP_USER or not Config.SMTP_PASSWORD:
        return jsonify({'success': False, 'message': 'SMTP未配置，请检查邮箱设置'}), 400

    data = request.get_json() or {}
    winner_ids = data.get('ids', [])
    subject = data.get('subject', Config.MAIL_DEFAULT_SUBJECT)

    query = Winner.query.filter_by(activity_id=id)
    if winner_ids:
        query = query.filter(Winner.id.in_(winner_ids))

    winners = query.all()
    if not winners:
        return jsonify({'success': False, 'message': '没有可发送的记录'}), 400

    sent = 0
    failed = 0
    errors_detail = []

    try:
        server = smtplib.SMTP_SSL(Config.SMTP_HOST, Config.SMTP_PORT, timeout=30)
        server.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
    except Exception as e:
        return jsonify({'success': False, 'message': f'SMTP连接失败: {str(e)}'}), 500

    for winner in winners:
        if not winner.email:
            failed += 1
            winner.email_error = '缺少邮箱地址'
            continue

        content = render_email_content(winner, activity)

        msg = MIMEMultipart()
        msg['From'] = f'{Config.MAIL_SENDER_NAME} <{Config.SMTP_USER}>'
        msg['To'] = winner.email
        msg['Subject'] = subject
        msg.attach(MIMEText(content, 'plain', 'utf-8'))

        try:
            server.sendmail(Config.SMTP_USER, [winner.email], msg.as_string())
            winner.email_sent = True
            winner.email_sent_at = datetime.utcnow()
            winner.email_error = None
            sent += 1
        except Exception as e:
            winner.email_sent = False
            winner.email_error = str(e)
            errors_detail.append(f'{winner.name}({winner.email}): {str(e)}')
            failed += 1

    server.quit()
    db.session.commit()

    log_operation('send_email', f'活动[{activity.name}]发送邮件: 成功 {sent}, 失败 {failed}')

    return jsonify({
        'success': True,
        'message': f'发送完成: 成功 {sent} 封, 失败 {failed} 封',
        'sent': sent,
        'failed': failed,
        'errors': errors_detail[:10]
    })


@app.route('/api/email/<int:id>/retry', methods=['POST'])
@login_required
def api_email_retry(id):
    """Retry sending emails to winners that previously failed for an activity."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    if not Config.SMTP_USER or not Config.SMTP_PASSWORD:
        return jsonify({'success': False, 'message': 'SMTP未配置'}), 400

    # Find winners with email but not sent, or with previous errors
    winners = Winner.query.filter(
        Winner.activity_id == id,
        Winner.email.isnot(None),
        Winner.email != '',
        ((Winner.email_sent == False) | (Winner.email_error.isnot(None)))
    ).all()

    data = request.get_json() or {}
    winner_ids = data.get('ids', [])
    if winner_ids:
        winners = [w for w in winners if w.id in winner_ids]

    if not winners:
        return jsonify({'success': False, 'message': '没有需要重试的记录'}), 400

    subject = data.get('subject', Config.MAIL_DEFAULT_SUBJECT)

    sent = 0
    failed = 0
    errors_detail = []

    try:
        server = smtplib.SMTP_SSL(Config.SMTP_HOST, Config.SMTP_PORT, timeout=30)
        server.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
    except Exception as e:
        return jsonify({'success': False, 'message': f'SMTP连接失败: {str(e)}'}), 500

    for winner in winners:
        content = render_email_content(winner, activity)

        msg = MIMEMultipart()
        msg['From'] = f'{Config.MAIL_SENDER_NAME} <{Config.SMTP_USER}>'
        msg['To'] = winner.email
        msg['Subject'] = subject
        msg.attach(MIMEText(content, 'plain', 'utf-8'))

        try:
            server.sendmail(Config.SMTP_USER, [winner.email], msg.as_string())
            winner.email_sent = True
            winner.email_sent_at = datetime.utcnow()
            winner.email_error = None
            sent += 1
        except Exception as e:
            winner.email_sent = False
            winner.email_error = str(e)
            errors_detail.append(f'{winner.name}({winner.email}): {str(e)}')
            failed += 1

    server.quit()
    db.session.commit()

    log_operation('retry_email', f'活动[{activity.name}]重试发送邮件: 成功 {sent}, 失败 {failed}')

    return jsonify({
        'success': True,
        'message': f'重试完成: 成功 {sent} 封, 失败 {failed} 封',
        'sent': sent,
        'failed': failed,
        'errors': errors_detail[:10]
    })


# ===========================================================================
# SCAN API (no login required - for pickup verification)
# ===========================================================================

@app.route('/api/scan', methods=['POST'])
def api_scan():
    """Scan a QR code: parse, verify, and mark as collected."""
    data = request.get_json() or {}
    code = data.get('code', '').strip()

    if not code:
        return jsonify({'success': False, 'message': '扫描内容为空'}), 400

    parsed = parse_scan_code(code)
    if not parsed:
        return jsonify({'success': False, 'message': '无效的二维码格式'}), 400

    activity_id = parsed.get('activity_id')
    unique_code = parsed.get('unique_code')

    query = Winner.query.filter_by(unique_code=unique_code)
    if activity_id:
        query = query.filter_by(activity_id=activity_id)

    winner = query.first()
    if not winner:
        return jsonify({'success': False, 'message': '未找到对应的中奖记录'}), 404

    if winner.collected:
        return jsonify({
            'success': False,
            'message': f'该奖品已被领取 ({winner.collected_at.strftime("%Y-%m-%d %H:%M:%S") if winner.collected_at else ""})',
            'data': winner.to_dict()
        }), 409

    winner.collected = True
    winner.collected_at = datetime.utcnow()
    winner.updated_at = datetime.utcnow()
    db.session.commit()

    log_operation('scan', f'扫码领取: {winner.name} - {winner.prize_name} [{winner.unique_code}]',
                  operator=session.get('username', 'scan_terminal'))

    activity = Activity.query.get(winner.activity_id)
    return jsonify({
        'success': True,
        'message': '领取成功',
        'data': {
            'winner': winner.to_dict(),
            'activity_name': activity.name if activity else '',
            'pickup_time': activity.pickup_time if activity else '',
            'location': activity.location if activity else ''
        }
    })


# ===========================================================================
# EXPORT API
# ===========================================================================

@app.route('/api/export/<int:id>', methods=['GET'])
@login_required
def api_export(id):
    """Export all winner data for an activity as Excel."""
    activity = Activity.query.get(id)
    if not activity:
        return jsonify({'success': False, 'message': '活动不存在'}), 404

    winners = Winner.query.filter_by(activity_id=id).order_by(Winner.id.asc()).all()
    data = [w.to_dict() for w in winners]

    df = pd.DataFrame(data)
    column_map = {
        'id': 'ID', 'name': '姓名', 'employee_no': '工号', 'prize_name': '奖品名称',
        'email': '邮箱', 'department': '部门', 'email_matched': '邮箱匹配',
        'match_status': '匹配状态', 'unique_code': '唯一码',
        'collected': '已领取', 'collected_at': '领取时间',
        'email_sent': '已发送邮件', 'email_sent_at': '发送时间',
        'email_error': '邮件错误', 'created_at': '创建时间', 'updated_at': '更新时间'
    }
    # Only rename columns that exist
    rename = {k: v for k, v in column_map.items() if k in df.columns}
    df.rename(columns=rename, inplace=True)

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name=f'{activity.name}')
    output.seek(0)

    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'{activity.name}_中奖名单.xlsx'
    )


# ===========================================================================
# LOGS API
# ===========================================================================

@app.route('/api/logs', methods=['GET'])
@login_required
def api_logs_list():
    """List all operation logs."""
    logs = OperationLog.query.order_by(OperationLog.id.desc()).limit(500).all()
    return jsonify({'success': True, 'data': [log.to_dict() for log in logs]})


@app.route('/api/logs/clear', methods=['POST'])
@login_required
def api_logs_clear():
    """Clear all operation logs."""
    count = OperationLog.query.delete()
    db.session.commit()
    log_operation('clear_logs', f'清空操作日志: {count} 条记录被删除')
    return jsonify({'success': True, 'message': f'已清空 {count} 条日志'})


# ===========================================================================
# SYSTEM API
# ===========================================================================

@app.route('/api/system/clear_test_data', methods=['POST'])
@login_required
def api_clear_test_data():
    """Clear all test data: employees, activities (cascade), and logs."""
    winner_count = Winner.query.delete()
    activity_count = Activity.query.delete()
    employee_count = Employee.query.delete()
    log_count = OperationLog.query.delete()
    db.session.commit()

    # Also clear QR code files
    qr_folder = os.path.join(app.root_path, Config.QR_CODE_FOLDER)
    if os.path.exists(qr_folder):
        for f in os.listdir(qr_folder):
            try:
                os.remove(os.path.join(qr_folder, f))
            except OSError:
                pass

    log_operation('clear_test_data',
                  f'清空测试数据: 活动 {activity_count}, 中奖记录 {winner_count}, 员工 {employee_count}, 日志 {log_count}')

    return jsonify({
        'success': True,
        'message': f'已清空: 活动 {activity_count}, 中奖记录 {winner_count}, 员工 {employee_count}, 日志 {log_count}'
    })


# ===========================================================================
# STARTUP
# ===========================================================================

if __name__ == '__main__':
    with app.app_context():
        db.create_all()

    def open_browser():
        webbrowser.open_new('http://127.0.0.1:5000')

    threading.Timer(1.0, open_browser).start()
    app.run(host='0.0.0.0', port=5000, debug=True)