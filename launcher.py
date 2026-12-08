"""本地演示入口，自动选择空闲端口并打开浏览器。"""
import os
import socket
import threading
import webbrowser
from app import create_app,seed

def free_port():
    for port in range(5000,5021):
        with socket.socket() as sock:
            try:sock.bind(('127.0.0.1',port));return port
            except OSError:continue
    raise RuntimeError('5000—5020端口均被占用，请关闭其他服务后重试')

if __name__=='__main__':
    app=create_app();password=seed(app.config['DATABASE'])
    port=free_port();url=f'http://127.0.0.1:{port}'
    print(f'拾光校园二手交易平台\n访问地址：{url}\n按 Ctrl+C 停止服务。')
    if password:
        print(f'本机首次初始化 demo_buyer、demo_seller 和 admin，演示密码：{password}')
    if os.environ.get('NO_BROWSER')!='1':threading.Timer(1.2,lambda:webbrowser.open(url)).start()
    app.run(host='127.0.0.1',port=port,debug=False)
