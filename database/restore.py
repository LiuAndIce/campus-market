"""从SQL导出文件恢复到指定的新库，禁止覆盖已有文件。"""
import sqlite3,sys
from pathlib import Path
if len(sys.argv)!=3:
    raise SystemExit('用法：runtime\\python.exe database\\restore.py SQL文件 新数据库路径')
source,target=map(Path,sys.argv[1:])
if target.exists():raise SystemExit('目标数据库已存在，为保护数据已退出')
con=sqlite3.connect(target)
try:
    con.executescript(source.read_text(encoding='utf8'))
    print('恢复完成：',target,'；完整性：',con.execute('PRAGMA integrity_check').fetchone()[0])
finally:con.close()
