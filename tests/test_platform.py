"""独立临时数据库集成测试；不会修改演示库。python -m unittest discover -s tests -v"""
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from PIL import Image
from app import create_app, seed


class PlatformTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.seed_tmp = tempfile.TemporaryDirectory()
        cls.seed_path = str(Path(cls.seed_tmp.name)/'seed.db')
        create_app({'DATABASE':cls.seed_path,'SECRET_KEY':'test-only'})
        cls.password=seed(cls.seed_path)

    @classmethod
    def tearDownClass(cls):
        cls.seed_tmp.cleanup()

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=str(Path(self.tmp.name)/'test.db')
        with closing(sqlite3.connect(self.seed_path)) as source, closing(sqlite3.connect(self.path)) as dest:
            source.backup(dest)
        self.app=create_app({'TESTING':True,'DATABASE':self.path,'SECRET_KEY':'test-only'})
        self.buyer=self.app.test_client();self.seller=self.app.test_client();self.admin=self.app.test_client()
        for client,name in [(self.buyer,'demo_buyer'),(self.seller,'demo_seller'),(self.admin,'admin')]:
            self.post(client,'/login',username=name,password=self.password)

    def tearDown(self):
        self.tmp.cleanup()

    def post(self,client,path,**data):
        client.get('/')
        with client.session_transaction() as sess: data['csrf']=sess['csrf']
        return client.post(path,data=data)

    def scalar(self,sql):
        with closing(sqlite3.connect(self.path)) as con:return con.execute(sql).fetchone()[0]

    def order(self,pid=1):
        self.assertEqual(self.post(self.buyer,f'/cart/{pid}/add').status_code,302)
        self.assertEqual(self.post(self.buyer,'/checkout',location='图书馆南门').status_code,302)
        return self.scalar('SELECT max(id) FROM orders')

    def complete(self):
        oid=self.order()
        for client,action in [(self.buyer,'pay'),(self.seller,'deliver'),(self.buyer,'receive')]:
            self.assertEqual(self.post(client,f'/order/{oid}/{action}').status_code,302)
        return oid

    def fields(self):
        return dict(title='测试教材书籍',description='保存完好的教材书籍，内容完整可正常阅读。',category='教材书籍',condition='九成新',price='25.50',location='图书馆南门')

    def test_01_register_and_duplicate(self):
        """注册成功，重复用户名或学号被拒绝"""
        c=self.app.test_client();data=dict(username='newstudent',nickname='新同学',student_id='2024105110999',password='Test12345')
        self.assertEqual(self.post(c,'/register',**data).status_code,302)
        self.assertEqual(self.post(c,'/register',**data).status_code,400)

    def test_02_bad_login(self):
        """错误密码不能登录"""
        self.assertEqual(self.post(self.app.test_client(),'/login',username='demo_buyer',password='wrongpass').status_code,400)

    def test_03_search_filter_sort(self):
        """商品查询、分类与价格排序"""
        r=self.buyer.get('/?category=数码电子&sort=price_up').get_data(as_text=True)
        self.assertLess(r.index('便携机械键盘'),r.index('无线降噪头戴耳机'))
        self.assertNotIn('复古护眼台灯',r)
        self.assertIn('高等数学',self.buyer.get('/?q=高等数学').get_data(as_text=True))

    def test_04_publish_approval(self):
        """商品发布待审核，通过后前台可见"""
        self.post(self.seller,'/publish',**self.fields());pid=self.scalar('SELECT max(id) FROM products')
        self.assertEqual(self.scalar(f'SELECT status FROM products WHERE id={pid}'),'pending')
        self.assertEqual(self.buyer.get(f'/product/{pid}').status_code,404)
        self.assertEqual(self.post(self.admin,f'/admin/product/{pid}',action='approve').status_code,302)
        self.assertEqual(self.buyer.get(f'/product/{pid}').status_code,200)

    def test_05_edit_reaudit(self):
        """编辑在售商品后重新进入审核"""
        self.assertEqual(self.post(self.seller,'/product/1/edit',**self.fields()).status_code,302)
        self.assertEqual(self.scalar('SELECT status FROM products WHERE id=1'),'pending')

    def test_06_offline_relist_delete(self):
        """下架、重新送审和删除完成真实数据库写入"""
        self.post(self.seller,'/product/1/offline')
        self.assertEqual(self.scalar('SELECT status FROM products WHERE id=1'),'offline')
        self.post(self.seller,'/product/1/relist')
        self.assertEqual(self.scalar('SELECT status FROM products WHERE id=1'),'pending')
        self.post(self.seller,'/product/1/delete')
        self.assertEqual(self.scalar('SELECT count(*) FROM products WHERE id=1'),0)

    def test_07_invalid_prices(self):
        """负数、NaN、越界和超两位小数价格被拒绝"""
        for price in ['-1','NaN','100000','1.001']:
            data=self.fields();data['price']=price
            self.assertEqual(self.post(self.seller,'/publish',**data).status_code,400)

    def test_08_invalid_image(self):
        """伪装为图片的文本文件被拒绝"""
        data=self.fields();data['image']=(io.BytesIO(b'not a real image'),'fake.jpg')
        self.assertEqual(self.post(self.seller,'/publish',**data).status_code,400)

    def test_09_csrf(self):
        """缺少防伪令牌的写请求被拒绝"""
        self.assertEqual(self.buyer.post('/cart/1/add').status_code,400)

    def test_10_owner_permission(self):
        """非所有者不能修改、下架或删除商品"""
        for path in ['/product/1/edit','/product/1/offline','/product/1/delete']:
            self.assertEqual(self.post(self.buyer,path,**self.fields()).status_code,403)

    def test_11_admin_permission(self):
        """普通用户不能访问管理页面、审核或导出"""
        self.assertEqual(self.buyer.get('/admin').status_code,403)
        self.assertEqual(self.buyer.get('/admin/export').status_code,403)
        self.assertEqual(self.post(self.buyer,'/admin/product/1',action='approve').status_code,403)

    def test_12_cart_unique_and_remove(self):
        """购物车去重及移除"""
        self.post(self.buyer,'/cart/1/add');self.post(self.buyer,'/cart/1/add')
        self.assertEqual(self.scalar('SELECT count(*) FROM cart'),1)
        self.post(self.buyer,'/cart/1/remove')
        self.assertEqual(self.scalar('SELECT count(*) FROM cart'),0)

    def test_13_self_purchase(self):
        """卖家不能购买自己的商品"""
        self.assertEqual(self.post(self.seller,'/cart/1/add').status_code,400)

    def test_14_checkout_price_and_stock(self):
        """下单使用服务器价格并锁定商品"""
        self.post(self.buyer,'/cart/1/add')
        self.post(self.buyer,'/checkout',location='图书馆南门',amount='1')
        self.assertEqual(self.scalar('SELECT amount FROM orders'),1800)
        self.assertEqual(self.scalar('SELECT status FROM products WHERE id=1'),'reserved')

    def test_15_empty_checkout(self):
        """空购物车不能创建订单"""
        self.assertEqual(self.post(self.buyer,'/checkout',location='图书馆南门').status_code,400)

    def test_16_stale_cart_atomicity(self):
        """混有失效商品时整单回滚"""
        self.post(self.buyer,'/cart/1/add');self.post(self.buyer,'/cart/2/add')
        self.post(self.seller,'/product/2/offline')
        self.assertEqual(self.post(self.buyer,'/checkout',location='图书馆南门').status_code,409)
        self.assertEqual(self.scalar('SELECT count(*) FROM orders'),0)
        self.assertEqual(self.scalar('SELECT status FROM products WHERE id=1'),'available')

    def test_17_complete_workflow(self):
        """下单、付款、交付、收货、评价全链路"""
        oid=self.complete()
        self.assertEqual(self.post(self.buyer,f'/order/{oid}/review',rating='5',content='物品完好，交易顺利').status_code,302)
        self.assertEqual(self.scalar('SELECT status FROM orders'),'completed')
        self.assertEqual(self.scalar('SELECT status FROM products WHERE id=1'),'sold')
        self.assertEqual(self.scalar('SELECT rating FROM reviews'),5)

    def test_18_transition_guard(self):
        """未付款不可收货，已付款不可重复支付"""
        oid=self.order()
        self.assertEqual(self.post(self.buyer,f'/order/{oid}/receive').status_code,409)
        self.post(self.buyer,f'/order/{oid}/pay')
        self.assertEqual(self.post(self.buyer,f'/order/{oid}/pay').status_code,409)

    def test_19_order_permission(self):
        """订单操作必须由对应买家或卖家发起"""
        oid=self.order()
        self.assertEqual(self.post(self.seller,f'/order/{oid}/pay').status_code,403)
        self.post(self.buyer,f'/order/{oid}/pay')
        self.assertEqual(self.post(self.buyer,f'/order/{oid}/deliver').status_code,403)

    def test_20_cancel_release(self):
        """取消未付款订单后商品恢复在售并可再次下单"""
        oid=self.order();self.post(self.buyer,f'/order/{oid}/cancel')
        self.assertEqual(self.scalar('SELECT status FROM products WHERE id=1'),'available')
        self.order()
        self.assertEqual(self.scalar('SELECT count(*) FROM orders'),2)

    def test_21_review_once(self):
        """未完成订单不能评价，完成后只能评价一次"""
        oid=self.order()
        self.assertEqual(self.post(self.buyer,f'/order/{oid}/review',rating='5',content='测试评价').status_code,409)
        for c,a in [(self.buyer,'pay'),(self.seller,'deliver'),(self.buyer,'receive')]:self.post(c,f'/order/{oid}/{a}')
        self.post(self.buyer,f'/order/{oid}/review',rating='5',content='测试评价')
        self.assertEqual(self.post(self.buyer,f'/order/{oid}/review',rating='5',content='重复评价').status_code,409)

    def test_22_disabled_session(self):
        """停用用户后现有会话也失效，启用后可重新登录"""
        self.post(self.admin,'/admin/user/1')
        self.assertEqual(self.buyer.get('/profile').status_code,302)
        self.assertEqual(self.post(self.buyer,'/login',username='demo_buyer',password=self.password).status_code,400)
        self.post(self.admin,'/admin/user/1')
        self.assertEqual(self.post(self.buyer,'/login',username='demo_buyer',password=self.password).status_code,302)

    def test_23_notifications_and_profile(self):
        """个人资料保存以及消息标为已读"""
        self.post(self.buyer,'/profile',nickname='买家同学',location='教学楼门口',bio='循环利用校园好物')
        self.assertEqual(self.scalar('SELECT location FROM users WHERE id=1'),'教学楼门口')
        self.post(self.buyer,'/messages')
        self.assertEqual(self.scalar('SELECT count(*) FROM notifications WHERE user_id=1 AND is_read=0'),0)

    def test_24_admin_stats_export(self):
        """统计报表只累计已完成交易且导出真实订单"""
        self.complete()
        self.assertIn('18.00',self.admin.get('/admin').get_data(as_text=True))
        response=self.admin.get('/admin/export')
        self.assertEqual(response.status_code,200)
        self.assertIn('已完成',response.get_data(as_text=True))

    def test_25_concurrent_checkout(self):
        """两个买家同时下单同一商品，仅一人成功"""
        second=self.app.test_client()
        self.post(second,'/register',username='buyer2',nickname='另一买家',student_id='2024105110998',password=self.password)
        self.post(second,'/login',username='buyer2',password=self.password)
        for c in [self.buyer,second]:self.post(c,'/cart/1/add')
        def checkout(c):return self.post(c,'/checkout',location='图书馆南门').status_code
        with ThreadPoolExecutor(max_workers=2) as pool: codes=list(pool.map(checkout,[self.buyer,second]))
        self.assertEqual(sorted(codes),[302,409])
        self.assertEqual(self.scalar('SELECT count(*) FROM orders'),1)

    def test_26_html_escape_and_sql_parameter(self):
        """脚本文本被转义，SQL注入字符串不绕过查询"""
        data=self.fields();data['title']='<script>alert(1)</script>'
        self.post(self.seller,'/publish',**data)
        html=self.seller.get('/mine').get_data(as_text=True)
        self.assertIn('&lt;script&gt;',html)
        self.assertNotIn('<script>alert(1)</script>',html)
        c=self.app.test_client()
        self.assertEqual(self.post(c,'/login',username="' OR 1=1 --",password=self.password).status_code,400)

    def test_27_reject_and_resubmit(self):
        """审核驳回说明原因，卖家修改后可重新审核"""
        self.post(self.seller,'/publish',**self.fields());pid=self.scalar('SELECT max(id) FROM products')
        self.post(self.admin,f'/admin/product/{pid}',action='reject',reason='请补充物品使用情况')
        self.assertEqual(self.scalar(f'SELECT status FROM products WHERE id={pid}'),'rejected')
        self.post(self.seller,f'/product/{pid}/edit',**self.fields())
        self.assertEqual(self.scalar(f'SELECT status FROM products WHERE id={pid}'),'pending')

    def test_28_reserved_protection(self):
        """交易中的商品禁止修改、删除和下架"""
        self.order()
        for path in ['/product/1/edit','/product/1/delete','/product/1/offline']:
            self.assertEqual(self.post(self.seller,path,**self.fields()).status_code,409)

if __name__=='__main__':unittest.main(verbosity=2)
