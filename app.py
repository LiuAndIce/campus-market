"""拾光校园二手交易平台：Flask + SQLite，金额统一用分存储。"""
from contextlib import contextmanager, closing
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
import csv
import io
import os
import secrets
import sqlite3
import uuid

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for, Response
from PIL import Image, UnidentifiedImageError
from werkzeug.security import generate_password_hash, check_password_hash

ROOT = Path(__file__).resolve().parent
CATEGORIES = ['教材书籍', '数码电子', '宿舍生活', '运动户外', '文具周边']
CONDITIONS = ['全新', '九成新', '八成新', '七成新']
LABELS = dict(pending='待审核', available='在售', rejected='审核未通过', offline='已下架', reserved='交易中', sold='已售出',
              unpaid='待付款', paid='待交付', delivered='待收货', completed='已完成', cancelled='已取消')


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.update(DATABASE=str(ROOT / 'database' / 'campus.db'), MAX_CONTENT_LENGTH=5*1024*1024,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax')
    if test_config:
        app.config.update(test_config)
    if not app.config.get('SECRET_KEY'):
        secret_path = ROOT / 'database' / '.session_secret'
        if not secret_path.exists():
            secret_path.write_text(secrets.token_hex(32), encoding='ascii')
        app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or secret_path.read_text().strip()

    def db():
        if 'db' not in g:
            g.db = sqlite3.connect(app.config['DATABASE'], timeout=15, isolation_level=None)
            g.db.row_factory = sqlite3.Row
            g.db.execute('PRAGMA foreign_keys=ON')
            g.db.execute('PRAGMA journal_mode=WAL')
        return g.db

    @app.teardown_appcontext
    def close_db(error=None):
        connection = g.pop('db', None)
        if connection:
            connection.close()

    @contextmanager
    def transaction():
        connection = db()
        connection.execute('BEGIN IMMEDIATE')
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    def notify(user_id, text):
        db().execute('INSERT INTO notifications(user_id,content) VALUES (?,?)', (user_id, text))

    def audit(action, target):
        db().execute('INSERT INTO audit_logs(actor_id,action,target) VALUES (?,?,?)', (g.user['id'], action, str(target)))

    @app.before_request
    def identity_and_csrf():
        g.user = db().execute('SELECT * FROM users WHERE id=?', (session.get('uid'),)).fetchone()
        if g.user and not g.user['active']:
            session.clear()
            g.user = None
        session.setdefault('csrf', secrets.token_hex(24))
        if request.method == 'POST':
            if not secrets.compare_digest(session['csrf'], request.form.get('csrf', '')):
                abort(400, '表单已过期，请刷新页面后重试')

    def login_required(fn):
        @wraps(fn)
        def inner(*args, **kwargs):
            if not g.user:
                flash('请先登录后继续操作', 'error')
                return redirect(url_for('login'))
            return fn(*args, **kwargs)
        return inner

    def admin_required(fn):
        @wraps(fn)
        @login_required
        def inner(*args, **kwargs):
            if g.user['role'] != 'admin':
                abort(403, '此页面仅供管理员访问')
            return fn(*args, **kwargs)
        return inner

    def text(name, low=1, high=200):
        value = request.form.get(name, '').strip()
        if not low <= len(value) <= high:
            raise ValueError(f'{name}字段长度应为{low}至{high}个字符')
        return value

    @app.context_processor
    def context():
        unread = db().execute('SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0', (session.get('uid'),)).fetchone()[0]
        cart_count = db().execute('SELECT COUNT(*) FROM cart WHERE user_id=?', (session.get('uid'),)).fetchone()[0]
        return dict(user=g.user, csrf=session['csrf'], categories=CATEGORIES, conditions=CONDITIONS, labels=LABELS,
                    unread=unread, cart_count=cart_count)

    app.jinja_env.filters['money'] = lambda cents: f'{cents / 100:.2f}'

    @app.errorhandler(ValueError)
    def invalid(error):
        return render_template('error.html', message=str(error), code=400), 400

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    @app.errorhandler(413)
    def http_error(error):
        message = '图片不能超过5MB' if error.code == 413 else error.description
        return render_template('error.html', message=message, code=error.code), error.code

    @app.route('/')
    def index():
        query, category, sort = request.args.get('q', '').strip(), request.args.get('category', ''), request.args.get('sort', 'new')
        params = []
        where = "p.status='available' AND u.active=1"
        if query:
            where += ' AND (p.title LIKE ? OR p.description LIKE ?)'
            params.extend(['%'+query+'%']*2)
        if category:
            where += ' AND p.category=?'
            params.append(category)
        order = {'new': 'p.id DESC', 'price_up': 'p.price ASC', 'price_down': 'p.price DESC'}.get(sort, 'p.id DESC')
        items = db().execute(f'SELECT p.*,u.nickname FROM products p JOIN users u ON p.seller_id=u.id WHERE {where} ORDER BY {order}', params).fetchall()
        return render_template('index.html', items=items, query=query, category=category, sort=sort)

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if request.method == 'POST':
            person = db().execute('SELECT * FROM users WHERE username=?', (request.form.get('username', ''),)).fetchone()
            if not person or not check_password_hash(person['password_hash'], request.form.get('password', '')) or not person['active']:
                return render_template('auth.html', register=False, error='账号或密码错误，或账号已停用'), 400
            session.clear()
            session.update(uid=person['id'], csrf=secrets.token_hex(24))
            flash('登录成功，欢迎回来')
            return redirect(url_for('admin' if person['role']=='admin' else 'index'))
        return render_template('auth.html', register=False)

    @app.route('/register', methods=['GET', 'POST'])
    def register():
        if request.method == 'POST':
            username, nickname, student_id, password = text('username', 3, 24), text('nickname', 2, 20), text('student_id', 6, 20), text('password', 8, 72)
            if not username.isascii() or not all(c.isalnum() or c=='_' for c in username) or not student_id.isdigit():
                raise ValueError('用户名使用英文字母、数字或下划线，学号使用数字')
            try:
                db().execute('INSERT INTO users(username,password_hash,nickname,student_id) VALUES (?,?,?,?)',
                             (username, generate_password_hash(password), nickname, student_id))
            except sqlite3.IntegrityError:
                raise ValueError('用户名或学号已注册')
            flash('注册成功，请登录')
            return redirect(url_for('login'))
        return render_template('auth.html', register=True)

    @app.post('/logout')
    def logout():
        session.clear()
        return redirect(url_for('index'))

    @app.get('/product/<int:pid>')
    def detail(pid):
        item = db().execute('SELECT p.*,u.nickname,u.active FROM products p JOIN users u ON p.seller_id=u.id WHERE p.id=?', (pid,)).fetchone()
        if not item:
            abort(404, '商品不存在')
        owner = g.user and (g.user['id']==item['seller_id'] or g.user['role']=='admin')
        buyer = g.user and db().execute("SELECT 1 FROM orders WHERE product_id=? AND buyer_id=? AND status!='cancelled'", (pid,g.user['id'])).fetchone()
        if (item['status'] in ('pending','rejected','offline') or not item['active']) and not (owner or buyer):
            abort(404, '商品暂不可见')
        reviews = db().execute('SELECT r.*,u.nickname FROM reviews r JOIN orders o ON r.order_id=o.id JOIN users u ON r.user_id=u.id WHERE o.product_id=?', (pid,)).fetchall()
        return render_template('detail.html', item=item, reviews=reviews)

    def product_fields(old=None):
        title, description, location = text('title', 2, 60), text('description', 10, 1000), text('location', 2, 60)
        category, condition = request.form.get('category'), request.form.get('condition')
        if category not in CATEGORIES or condition not in CONDITIONS:
            raise ValueError('请选择有效的分类和成色')
        try:
            value = Decimal(request.form.get('price', ''))
            if not value.is_finite() or value < Decimal('.01') or value > Decimal('99999.99') or value*100 != (value*100).to_integral_value():
                raise ValueError('价格应为0.01至99999.99元，最多两位小数')
            price = int(value*100)
        except InvalidOperation:
            raise ValueError('请输入正确的价格')
        image = old['image'] if old else 'images/default.svg'
        upload = request.files.get('image')
        if upload and upload.filename:
            try:
                with Image.open(upload.stream) as photo:
                    if photo.format not in ('JPEG','PNG','WEBP') or photo.width*photo.height > 24000000:
                        raise ValueError('仅支持2400万像素以内的 JPG、PNG、WEBP 图片')
                    photo = photo.convert('RGB')
                    photo.thumbnail((1200,1200))
                    folder = ROOT / 'static' / 'uploads'
                    folder.mkdir(exist_ok=True)
                    image = 'uploads/'+uuid.uuid4().hex+'.jpg'
                    photo.save(ROOT / 'static' / image, 'JPEG', quality=88)
            except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
                raise ValueError('文件不是有效图片')
        return title, description, category, price, condition, image, location

    @app.route('/publish', methods=['GET','POST'])
    @login_required
    def publish():
        if request.method=='POST':
            values = product_fields()
            with transaction():
                pid = db().execute('INSERT INTO products(seller_id,title,description,category,price,condition,image,location) VALUES (?,?,?,?,?,?,?,?)', (g.user['id'],*values)).lastrowid
                audit('发布商品', pid)
            flash('商品已提交审核，通过后展示在集市')
            return redirect(url_for('mine'))
        return render_template('publish.html', item=None)

    @app.route('/product/<int:pid>/edit', methods=['GET','POST'])
    @login_required
    def edit(pid):
        item = db().execute('SELECT * FROM products WHERE id=? AND seller_id=?', (pid,g.user['id'])).fetchone()
        if not item:
            abort(403, '只能编辑自己发布的商品')
        if item['status'] in ('reserved','sold'):
            abort(409, '交易中的商品不可修改')
        if request.method=='POST':
            values = product_fields(item)
            with transaction():
                changed = db().execute("UPDATE products SET title=?,description=?,category=?,price=?,condition=?,image=?,location=?,status='pending',reason='' WHERE id=? AND status NOT IN ('reserved','sold')", (*values,pid)).rowcount
                if not changed:
                    abort(409,'商品状态已改变，请刷新')
                audit('编辑商品并重新送审',pid)
            flash('商品已更新，等待重新审核')
            return redirect(url_for('mine'))
        return render_template('publish.html', item=item)

    @app.post('/product/<int:pid>/<action>')
    @login_required
    def product_action(pid, action):
        with transaction():
            item = db().execute('SELECT * FROM products WHERE id=? AND seller_id=?',(pid,g.user['id'])).fetchone()
            if not item:
                abort(403,'只能管理自己的商品')
            if item['status'] in ('reserved','sold'):
                abort(409,'交易中或已售出的商品不可删除或上下架')
            if action=='delete':
                if db().execute('SELECT 1 FROM orders WHERE product_id=?',(pid,)).fetchone():
                    abort(409,'已有订单记录，请使用下架保留交易历史')
                db().execute('DELETE FROM cart WHERE product_id=?',(pid,))
                db().execute('DELETE FROM products WHERE id=?',(pid,))
            elif action in ('offline','relist'):
                db().execute('UPDATE products SET status=?,reason=? WHERE id=?', ('offline' if action=='offline' else 'pending','',pid))
            else:
                abort(404)
            audit('商品操作:'+action,pid)
        flash('操作成功')
        return redirect(url_for('mine'))

    @app.get('/mine')
    @login_required
    def mine():
        items = db().execute('SELECT * FROM products WHERE seller_id=? ORDER BY id DESC',(g.user['id'],)).fetchall()
        return render_template('mine.html',items=items)

    @app.route('/profile', methods=['GET','POST'])
    @login_required
    def profile():
        if request.method=='POST':
            db().execute('UPDATE users SET nickname=?,location=?,bio=? WHERE id=?',(text('nickname',2,20),text('location',2,60),text('bio',0,200),g.user['id']))
            flash('个人资料已保存')
            return redirect(url_for('profile'))
        return render_template('profile.html')

    @app.get('/cart')
    @login_required
    def cart():
        items = db().execute('SELECT p.*,u.nickname FROM cart c JOIN products p ON c.product_id=p.id JOIN users u ON p.seller_id=u.id WHERE c.user_id=?',(g.user['id'],)).fetchall()
        return render_template('cart.html',items=items,total=sum(x['price'] for x in items))

    @app.post('/cart/<int:pid>/<action>')
    @login_required
    def cart_action(pid,action):
        if action=='add':
            item = db().execute("SELECT p.* FROM products p JOIN users u ON p.seller_id=u.id WHERE p.id=? AND p.status='available' AND u.active=1",(pid,)).fetchone()
            if not item:
                abort(409,'商品已不可购买')
            if item['seller_id']==g.user['id']:
                abort(400,'不能购买自己发布的商品')
            db().execute('INSERT OR IGNORE INTO cart VALUES (?,?)',(g.user['id'],pid))
            flash('已加入购物车')
        elif action=='remove':
            db().execute('DELETE FROM cart WHERE user_id=? AND product_id=?',(g.user['id'],pid))
            flash('已移出购物车')
        else:
            abort(404)
        return redirect(url_for('cart'))

    @app.post('/checkout')
    @login_required
    def checkout():
        location = text('location',2,60)
        with transaction():
            items = db().execute('SELECT p.*,u.active FROM cart c JOIN products p ON p.id=c.product_id JOIN users u ON p.seller_id=u.id WHERE c.user_id=?',(g.user['id'],)).fetchall()
            if not items:
                abort(400,'购物车为空')
            if any(x['status']!='available' or not x['active'] or x['seller_id']==g.user['id'] for x in items):
                abort(409,'购物车中存在失效商品，请移除后重新下单')
            for item in items:
                number = 'SG'+uuid.uuid4().hex[:14].upper()
                db().execute('INSERT INTO orders(order_no,product_id,buyer_id,seller_id,title,amount,location) VALUES (?,?,?,?,?,?,?)',
                             (number,item['id'],g.user['id'],item['seller_id'],item['title'],item['price'],location))
                db().execute("UPDATE products SET status='reserved' WHERE id=?",(item['id'],))
                notify(item['seller_id'],f'商品「{item["title"]}」已被下单，等待买家付款。')
                audit('创建订单',number)
            db().execute('DELETE FROM cart WHERE user_id=?',(g.user['id'],))
        flash('订单创建成功，请完成模拟支付。每件二手商品独立生成一笔订单。')
        return redirect(url_for('orders'))

    @app.get('/orders')
    @login_required
    def orders():
        selling = request.args.get('view')=='selling'
        field = 'seller_id' if selling else 'buyer_id'
        items = db().execute(f'SELECT o.*,p.image,r.rating,r.content AS review FROM orders o JOIN products p ON o.product_id=p.id LEFT JOIN reviews r ON r.order_id=o.id WHERE o.{field}=? ORDER BY o.id DESC',(g.user['id'],)).fetchall()
        return render_template('orders.html',items=items,selling=selling)

    @app.post('/order/<int:oid>/<action>')
    @login_required
    def order_action(oid,action):
        transitions = {'pay':('unpaid','paid','buyer_id'),'cancel':('unpaid','cancelled','buyer_id'),
                       'deliver':('paid','delivered','seller_id'),'receive':('delivered','completed','buyer_id')}
        with transaction():
            order = db().execute('SELECT * FROM orders WHERE id=?',(oid,)).fetchone()
            if not order:
                abort(404,'订单不存在')
            if action=='review':
                if order['buyer_id']!=g.user['id']:
                    abort(403,'无权评价此订单')
                if order['status']!='completed':
                    abort(409,'收货完成后才能评价')
                rating = request.form.get('rating','')
                if rating not in ['1','2','3','4','5']:
                    raise ValueError('评分必须为1至5星')
                content = text('content',2,300)
                if db().execute('SELECT 1 FROM reviews WHERE order_id=?',(oid,)).fetchone():
                    abort(409,'该订单已经评价')
                db().execute('INSERT INTO reviews(order_id,user_id,rating,content) VALUES (?,?,?,?)',(oid,g.user['id'],int(rating),content))
                notify(order['seller_id'],f'订单{order["order_no"]}收到{rating}星评价：{content}')
            else:
                if action not in transitions:
                    abort(404)
                before,after,actor = transitions[action]
                if order[actor]!=g.user['id']:
                    abort(403,'无权操作此订单')
                if order['status']!=before:
                    abort(409,'订单状态已改变，不能重复操作或跳过步骤')
                db().execute('UPDATE orders SET status=? WHERE id=?',(after,oid))
                if action=='pay':
                    db().execute("UPDATE orders SET paid_at=datetime('now','+8 hours') WHERE id=?",(oid,))
                elif action=='cancel':
                    db().execute("UPDATE products SET status='available' WHERE id=?",(order['product_id'],))
                elif action=='receive':
                    db().execute("UPDATE products SET status='sold' WHERE id=?",(order['product_id'],))
                    db().execute("UPDATE orders SET completed_at=datetime('now','+8 hours') WHERE id=?",(oid,))
                other = order['seller_id'] if actor=='buyer_id' else order['buyer_id']
                notify(other,f'订单{order["order_no"]}状态更新为「{LABELS[after]}」。')
            audit('订单操作:'+action,order['order_no'])
        flash('操作成功'+('：模拟支付已完成，不产生真实扣款' if action=='pay' else ''))
        return redirect(url_for('orders',view='selling') if action=='deliver' else url_for('orders'))

    @app.route('/messages',methods=['GET','POST'])
    @login_required
    def messages():
        if request.method=='POST':
            db().execute('UPDATE notifications SET is_read=1 WHERE user_id=?',(g.user['id'],))
            return redirect(url_for('messages'))
        items = db().execute('SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC',(g.user['id'],)).fetchall()
        return render_template('messages.html',items=items)

    @app.get('/admin')
    @admin_required
    def admin():
        tab = request.args.get('tab','dashboard')
        stats = dict(db().execute('SELECT status,COUNT(*) FROM orders GROUP BY status').fetchall())
        revenue = db().execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='completed'").fetchone()[0]
        counts = {t:db().execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ['users','products','orders']}
        pending = db().execute("SELECT COUNT(*) FROM products WHERE status='pending'").fetchone()[0]
        products = db().execute('SELECT p.*,u.nickname FROM products p JOIN users u ON p.seller_id=u.id ORDER BY p.id DESC').fetchall()
        users = db().execute('SELECT * FROM users ORDER BY id').fetchall()
        orders = db().execute('SELECT o.*,u.nickname FROM orders o JOIN users u ON o.buyer_id=u.id ORDER BY o.id DESC').fetchall()
        logs = db().execute('SELECT a.*,u.nickname FROM audit_logs a LEFT JOIN users u ON a.actor_id=u.id ORDER BY a.id DESC LIMIT 20').fetchall()
        return render_template('admin.html',tab=tab,stats=stats,revenue=revenue,counts=counts,pending=pending,products=products,users=users,orders=orders,logs=logs)

    @app.post('/admin/product/<int:pid>')
    @admin_required
    def moderate(pid):
        action = request.form.get('action')
        if action not in ('approve','reject','offline'):
            abort(400,'无效审核操作')
        reason = request.form.get('reason','').strip()
        if action in ('reject','offline') and not 2<=len(reason)<=200:
            raise ValueError('请填写2至200字的处理原因')
        with transaction():
            item = db().execute('SELECT * FROM products WHERE id=?',(pid,)).fetchone()
            if not item:
                abort(404)
            if (action in ('approve','reject') and item['status']!='pending') or (action=='offline' and item['status']!='available'):
                abort(409,'当前状态不支持此审核操作')
            state = {'approve':'available','reject':'rejected','offline':'offline'}[action]
            db().execute('UPDATE products SET status=?,reason=? WHERE id=?',(state,reason,pid))
            notify(item['seller_id'],f'商品「{item["title"]}」：{LABELS[state]}。{reason}')
            audit('商品审核:'+action,pid)
        flash('审核结果已保存并通知卖家')
        return redirect(url_for('admin',tab='products'))

    @app.post('/admin/user/<int:uid>')
    @admin_required
    def user_toggle(uid):
        with transaction():
            person = db().execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
            if not person or person['role']=='admin':
                abort(400,'不能停用管理员账号')
            db().execute('UPDATE users SET active=1-active WHERE id=?',(uid,))
            audit('切换用户启用状态',uid)
        flash('用户状态已更新')
        return redirect(url_for('admin',tab='users'))

    @app.get('/admin/export')
    @admin_required
    def export():
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['订单编号','商品','金额（元）','状态','创建时间'])
        for row in db().execute('SELECT * FROM orders ORDER BY id'):
            safe_title = "'"+row['title'] if row['title'].startswith(('=','+','-','@','\t','\r')) else row['title']
            writer.writerow([row['order_no'],safe_title,f'{row["amount"]/100:.2f}',LABELS[row['status']],row['created_at']])
        return Response('\ufeff'+output.getvalue(),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename=orders.csv'})

    with app.app_context():
        db().executescript((ROOT / 'database' / 'schema.sql').read_text(encoding='utf-8'))
    return app


def seed(database):
    """仅向空库写入教学演示数据，不覆盖已有数据。"""
    with closing(sqlite3.connect(database)) as con, con:
        if con.execute('SELECT COUNT(*) FROM users').fetchone()[0]:
            return
        password = secrets.token_urlsafe(18)
        for username,nickname,sid,role in [('demo_buyer','演示买家','100001','user'),('demo_seller','演示卖家','100002','user'),('admin','平台管理员','000000','admin')]:
            con.execute('INSERT INTO users(username,password_hash,nickname,student_id,role) VALUES (?,?,?,?,?)',
                        (username,generate_password_hash(password),nickname,sid,role))
        samples = [('高等数学 同济第七版','上下册齐全，少量铅笔笔记，适合新学期复习使用。','教材书籍',1800,'八成新','book'),
                   ('无线降噪头戴耳机','日常自习使用，耳罩干净，附充电线，支持现场试听。','数码电子',15900,'九成新','headphones'),
                   ('复古护眼台灯','三档色温可调，灯光柔和，底座稳固，宿舍自提。','宿舍生活',3500,'九成新','lamp'),
                   ('校园通勤自行车','车况良好，刹车灵敏，适合往返教学楼和宿舍。','运动户外',26000,'八成新','bike'),
                   ('便携机械键盘','青轴有线键盘，按键正常，已清洁，附原装数据线。','数码电子',8900,'九成新','keyboard'),
                   ('手账文具礼盒','闲置未拆封，含笔记本与彩色笔，适合记录日常。','文具周边',2200,'全新','stationery')]
        for title,desc,cat,price,condition,image in samples:
            con.execute("INSERT INTO products(seller_id,title,description,category,price,condition,image,location,status) VALUES (2,?,?,?,?,?,?,?,'available')",(title,desc,cat,price,condition,'images/'+image+'.svg','图书馆南门'))
        con.execute("INSERT INTO notifications(user_id,content) VALUES (1,'欢迎来到拾光校园。请在校内公共场所验货交付，支付功能为教学模拟。')")
        return password


if __name__=='__main__':
    application = create_app()
    password = seed(application.config['DATABASE'])
    if password:
        print(f'本机首次初始化 demo_buyer、demo_seller 和 admin，演示密码：{password}')
    application.run(host='127.0.0.1',port=int(os.environ.get('PORT','5000')),debug=False)
