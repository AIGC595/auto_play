import random
import time
import os
from datetime import datetime
from pathlib import Path

import requests
from lxml import html
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# 禁用 SSL 警告
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


SCRIPT_DIR = Path(__file__).resolve().parent
ENV_CANDIDATES = (
    SCRIPT_DIR / '.env',
    SCRIPT_DIR.parent / 'backend' / '.env',
)


def load_env():
    """从 .env 文件加载环境变量（已存在的环境变量优先）"""
    loaded = []
    for env_file in ENV_CANDIDATES:
        if not env_file.exists():
            continue
        for raw in env_file.read_text(encoding='utf-8-sig').splitlines():
            line = raw.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
        loaded.append(str(env_file))
    return loaded


# ──────────────────────────────────────────────
# 配置（可直接修改）
# ──────────────────────────────────────────────

CONFIG = {
    'delay_time_min': 5,      # 最小延迟（秒）
    'delay_time_max': 10,     # 最大延迟（秒）
    'urls_per_round': 8,      # 每轮访问文章数
    'max_rounds': 999999,     # 最大轮数（0 表示无限）
    'retry_times': 3,         # 文章访问失败重试次数
}

# 浏览器 UA 列表
UA_LIST = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.140 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.205 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.265 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.6834.84 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.6998.36 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.140 Safari/537.36',
]


# ──────────────────────────────────────────────
# 日志工具
# ──────────────────────────────────────────────

def get_log_filename():
    """获取当前日期对应的日志文件名"""
    date_str = datetime.now().strftime('%Y-%m-%d')
    return f'log_{date_str}.txt'


def log(message, log_type='info'):
    """输出日志到控制台和按日期命名的日志文件"""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    symbol_map = {'info': 'ℹ', 'success': '✓', 'warning': '⚠', 'error': '✗'}
    symbol = symbol_map.get(log_type, '•')
    
    # 控制台输出
    print(f'[{timestamp}] {symbol} {message}')
    
    # 写入按日期命名的日志文件
    try:
        log_file = get_log_filename()
        with open(log_file, 'a', encoding='utf-8') as f:
            f.write(f'[{timestamp}] [{log_type}] {message}\n')
    except Exception as e:
        print(f'写入日志文件失败: {e}')


def clear_old_logs(days=7):
    """清理指定天数之前的日志文件"""
    try:
        current_time = time.time()
        for filename in os.listdir('.'):
            if filename.startswith('log_') and filename.endswith('.txt'):
                file_path = os.path.join('.', filename)
                file_mtime = os.path.getmtime(file_path)
                if current_time - file_mtime > days * 24 * 3600:
                    os.remove(file_path)
                    print(f'✅ 已删除旧日志: {filename}')
    except Exception as e:
        print(f'清理旧日志失败: {e}')


# ──────────────────────────────────────────────
# CSDN 访问功能
# ──────────────────────────────────────────────

def get_headers():
    """随机获取浏览器请求头"""
    return {
        'User-Agent': random.choice(UA_LIST),
        'Referer': 'https://blog.csdn.net/',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'Accept-Encoding': 'gzip, deflate, br',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
    }


def make_session():
    """创建带重试的 Session"""
    session = requests.Session()
    session.verify = False
    retries = Retry(total=2, backoff_factor=1, status_forcelist=[500, 502, 503, 504])
    session.mount('https://', HTTPAdapter(max_retries=retries))
    session.mount('http://', HTTPAdapter(max_retries=retries))
    return session


def fetch_urls(base_url):
    """从博主主页获取文章链接"""
    try:
        session = make_session()
        resp = session.get(base_url, headers=get_headers(), timeout=15)
        resp.raise_for_status()
        
        tree = html.fromstring(resp.text)
        urls = tree.xpath('//article[@class="blog-list-box"]/a/@href')
        
        if not urls:
            urls = tree.xpath('//div[@class="article-list"]/div/a/@href')
        if not urls:
            urls = tree.xpath('//a[contains(@href, "/article/details/")]/@href')
        
        urls = list(dict.fromkeys([url for url in urls if url and '/article/details/' in url]))
        log(f'获取到 {len(urls)} 篇文章', 'info')
        return urls
    except Exception as e:
        log(f'抓取文章列表失败: {e}', 'error')
        return []


def visit_url(url, max_retries=3):
    """
    访问单个 URL，失败时重试
    返回: (是否成功, 状态信息)
    """
    session = make_session()
    
    for attempt in range(1, max_retries + 1):
        try:
            resp = session.get(url, headers=get_headers(), timeout=15)
            
            if resp.status_code == 521:
                if attempt < max_retries:
                    wait = random.randint(3, 5)
                    time.sleep(wait)
                    continue
                else:
                    return False, f'521 (重试{attempt}次)'
            
            if resp.status_code == 200:
                return True, '成功'
            else:
                if attempt < max_retries:
                    wait = random.randint(CONFIG['delay_time_min'], CONFIG['delay_time_min'] + 5)
                    time.sleep(wait)
                else:
                    return False, f'{resp.status_code} (重试{attempt}次)'
                    
        except Exception as e:
            if attempt < max_retries:
                wait = random.randint(CONFIG['delay_time_min'], CONFIG['delay_time_min'] + 5)
                time.sleep(wait)
            else:
                return False, f'异常: {str(e)[:30]}'
    
    return False, '未知错误'


def main():
    """主函数"""
    clear_old_logs(days=7)

    env_files = load_env()
    base_url = os.environ.get('CSDN_BASE_URL', '').strip()
    if not base_url:
        log('请配置 CSDN_BASE_URL（脚本同目录 .env、backend/.env 或系统环境变量）', 'error')
        return 2

    log('=' * 50, 'info')
    log('CSDN 自动访问启动', 'info')
    if env_files:
        log(f'已加载配置: {"，".join(env_files)}', 'info')
    log(f'目标: {base_url}', 'info')
    log(f'每轮 {CONFIG["urls_per_round"]} 篇 | 延迟 {CONFIG["delay_time_min"]}-{CONFIG["delay_time_max"]}s', 'info')
    log('=' * 50, 'info')

    delay_min = CONFIG['delay_time_min']
    delay_max = CONFIG['delay_time_max']
    urls_per_round = CONFIG['urls_per_round']
    max_rounds = CONFIG['max_rounds']
    retry_times = CONFIG['retry_times']
    
    round_num = 0
    last_urls = []
    total_visited = 0
    total_success = 0
    total_failed = 0
    
    try:
        while True:
            round_num += 1
            if max_rounds > 0 and round_num > max_rounds:
                log(f'已完成 {max_rounds} 轮，结束', 'success')
                break
            
            log(f'\n--- 第 {round_num} 轮 ---', 'info')
            
            urls = fetch_urls(base_url)
            if not urls and last_urls:
                urls = last_urls
                log('使用缓存列表', 'info')
            elif not urls:
                log('无可用 URL，等待30秒', 'warning')
                time.sleep(30)
                continue
            else:
                last_urls = urls
            
            targets = urls[:urls_per_round]
            
            round_success = 0
            round_failed = 0
            
            for i, url in enumerate(targets, 1):
                if i > 1:
                    delay = random.randint(delay_min, delay_max)
                    time.sleep(delay)
                
                # 访问文章（只显示文章ID，精简显示）
                article_id = url.split('/')[-1]
                ok, desc = visit_url(url, max_retries=retry_times)
                
                total_visited += 1
                if ok:
                    total_success += 1
                    round_success += 1
                    status = '✅'
                else:
                    total_failed += 1
                    round_failed += 1
                    status = '❌'
                
                # 精简日志：只显示状态和文章ID
                log(f'{status} {article_id} {desc}', 'success' if ok else 'error')
            
            log(f'第{round_num}轮完成: ✅{round_success} ❌{round_failed} | 累计 ✅{total_success} ❌{total_failed}', 'info')
            
            if max_rounds > 0 and round_num >= max_rounds:
                break
            
            log('休息5秒...', 'info')
            time.sleep(5)
        
        log('=' * 50, 'info')
        log(f'任务完成！共访问 {total_visited} 篇 (✅{total_success} ❌{total_failed})', 'success')
        log('=' * 50, 'info')
        
    except KeyboardInterrupt:
        log('用户中断', 'warning')
        log(f'共访问 {total_visited} 篇 (✅{total_success} ❌{total_failed})', 'info')
    except Exception as e:
        log(f'异常: {e}', 'error')
        import traceback
        log(traceback.format_exc(), 'error')


if __name__ == '__main__':
    try:
        import requests
        import lxml
    except ImportError as e:
        print(f'❌ 缺少依赖: {e}')
        print('请安装: pip install requests lxml')
        exit(1)
    
    main()