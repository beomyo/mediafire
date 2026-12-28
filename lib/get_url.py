"""Collect green download links from misskon.com and resolve OUO short links.

Imported by ``app.py``; the public entry point is :func:`execute`.
"""

import requests
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.adapters import HTTPAdapter
import time
from datetime import datetime
import os
import sys
import json
import threading
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from pathlib import Path
from typing import Dict, List, Tuple

from selenium import webdriver
from selenium.common.exceptions import MoveTargetOutOfBoundsException, TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from .config import load_config as load_shared_config, parse_tag_alias
from .verification import (
    PAGE_VERIFICATION_JS,
    click_verification_box,
    is_cloudflare_challenge,
)
from .runtime import (
    STATE,
    TOOLS,
    Cancelled,
    check_cancelled,
    project_path,
    report_progress,
    sleep_cancellable,
    write_text_atomic,
)


CHROME = TOOLS / 'chrome-win64' / 'chrome.exe'
CHROMEDRIVER = TOOLS / 'chromedriver-win64' / 'chromedriver.exe'
file_lock = threading.Lock()
MAX_RETRIES = 10
OUO_HOSTS = {'ouo.io', 'ouo.press'}
REQUEST_ATTEMPTS = 3
ARTICLE_WORKERS = 10


class PageFetchError(RuntimeError):
    """A tag page could not be fetched; the crawl should stop for this tag."""


def is_ouo_url(url: str) -> bool:
    hostname = (urlparse(url).hostname or '').lower().rstrip('.')
    return any(hostname == domain or hostname.endswith(f'.{domain}') for domain in OUO_HOSTS)


def normalize_ouo_url(url: str) -> str:
    parsed = urlparse(url)
    if not is_ouo_url(url):
        return url
    segments = [segment for segment in parsed.path.split('/') if segment]
    if len(segments) >= 2 and segments[0].casefold() == 'xreallcygo':
        path = f'/{segments[1]}'
    else:
        path = parsed.path or '/'
    return urlunparse((parsed.scheme, parsed.netloc, path, '', '', ''))

class MissKONDownloader:
    def __init__(self):
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        }
        self.session = requests.Session()
        self.session.headers.update(self.headers)
        # 忽略系统环境代理，避免非 misskon.com 的请求被意外代理。
        self.session.trust_env = False
        adapter = HTTPAdapter(pool_connections=20, pool_maxsize=40)
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)
        self.proxy_enabled = False
        self.proxy_url = None
        self.proxy_domains = set()

        # Cache the output-directory scan and the tag -> files index so a run
        # does not re-walk and re-read every historical JSON for every tag.
        self._data_files_cache: list[str] | None = None
        self._files_by_tag_cache: dict[str, list[str]] | None = None
        self.article_pool: ThreadPoolExecutor | None = None
        self.resume_file = STATE / "geturl-resume.json"
        self.resume_pages: dict[str, int] = {}

        # 用于保存已处理的标题，实现去重
        self.processed_urls = set()
        self.existing_data = []
        self.global_processed_titles = set()  # 全局标题去重集合（仅用于跳过头文件）
        self._output_root = 'output'
        self.run_output_dir = None
        self.link_workers = 2

    @property
    def output_root(self):
        return self._output_root

    @output_root.setter
    def output_root(self, value):
        self._output_root = str(value)
        self._invalidate_data_cache()

    def _invalidate_data_cache(self):
        self._data_files_cache = None
        self._files_by_tag_cache = None

    # -- retry bookkeeping -----------------------------------------------------
    def _resume_key(self, tag: str) -> str:
        return f"{os.path.abspath(self.output_root)}|{tag}"

    def _load_resume_state(self) -> None:
        try:
            data = json.loads(self.resume_file.read_text(encoding="utf-8"))
            self.resume_pages = {
                str(key): int(value) for key, value in data.items()
                if str(value).isdigit() and int(value) > 0
            } if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 - a missing/corrupt state file is fine
            self.resume_pages = {}

    def _save_resume_state(self) -> None:
        try:
            write_text_atomic(
                self.resume_file,
                json.dumps(self.resume_pages, ensure_ascii=False, indent=2) + "\n",
            )
        except OSError as error:
            print(f"保存采集恢复状态失败: {error}", file=sys.stderr)

    def _resume_until(self, tag: str) -> int:
        return int(self.resume_pages.get(self._resume_key(tag), 0) or 0)

    def _set_resume(self, tag: str, page: int) -> None:
        key = self._resume_key(tag)
        previous = self.resume_pages.get(key)
        if previous is None or page < previous:
            self.resume_pages[key] = page
            self._save_resume_state()

    def _clear_resume(self, tag: str) -> None:
        if self.resume_pages.pop(self._resume_key(tag), None) is not None:
            self._save_resume_state()

    def _data_files(self):
        """递归返回所有历史 JSON 文件（每个 run 只扫描一次）。"""
        if self._data_files_cache is None:
            if not os.path.exists(self.output_root):
                self._data_files_cache = []
            else:
                self._data_files_cache = [
                    os.path.join(root, name)
                    for root, _, files in os.walk(self.output_root)
                    for name in files if name.lower().endswith('.json')
                ]
        return list(self._data_files_cache)

    def _files_by_tag(self) -> dict[str, list[str]]:
        if self._files_by_tag_cache is None:
            cache: dict[str, list[str]] = {}
            for path in self._data_files():
                tag = os.path.splitext(os.path.basename(path))[0]
                cache.setdefault(tag, []).append(path)
            self._files_by_tag_cache = cache
        return self._files_by_tag_cache

    def _register_data_file(self, filepath: str) -> None:
        if self._data_files_cache is not None and filepath not in self._data_files_cache:
            self._data_files_cache.append(filepath)
        if self._files_by_tag_cache is not None:
            tag = os.path.splitext(os.path.basename(filepath))[0]
            paths = self._files_by_tag_cache.setdefault(tag, [])
            if filepath not in paths:
                paths.append(filepath)

    def _current_filepath(self, tag):
        if self.run_output_dir is None:
            self.run_output_dir = self.output_root
        return os.path.join(self.run_output_dir, f"{tag}.json")

    def load_config(self, config_path='config.json'):
        """从共享配置文件加载数据（默认值统一由 lib.config 提供）。"""
        if not os.path.exists(config_path):
            print(f"配置文件 {config_path} 不存在，使用默认配置")
        try:
            config = load_shared_config(config_path)
        except json.JSONDecodeError as e:
            print(f"配置文件格式错误: {e}")
            self._configure_proxy({})
            self.link_workers = 2
            return [], [], []
        self._configure_proxy(config.get('proxy', {}))
        try:
            self.link_workers = max(1, int(config.get('download', {}).get('link_workers', 2)))
        except (AttributeError, TypeError, ValueError):
            self.link_workers = 2
        # Config entries may be written as ``tag = alias``; the site only
        # needs the tag, while the alias is used when sorting processed
        # galleries into folders.
        return (
            [parse_tag_alias(item)[0] for item in config.get('others', [])],
            [parse_tag_alias(item)[0] for item in config.get('authors', [])],
            [parse_tag_alias(item)[0] for item in config.get('agencies', [])],
        )

    def _configure_proxy(self, proxy_config):
        """加载代理配置，仅允许配置的目标域名使用代理。"""
        proxy_config = proxy_config if isinstance(proxy_config, dict) else {}
        proxy_url = proxy_config.get('url', '')
        domains = proxy_config.get('domains', ['misskon.com'])
        if isinstance(domains, str):
            domains = [domains]

        self.proxy_enabled = bool(proxy_config.get('enabled', False) and proxy_url)
        self.proxy_url = proxy_url or None
        self.proxy_domains = {
            str(domain).lower().lstrip('.') for domain in domains
            if str(domain).strip()
        }
        if self.proxy_enabled:
            print(f"已启用按域名代理: {', '.join(sorted(self.proxy_domains))} -> {self.proxy_url}")

    def _get_request_proxies(self, url):
        """仅为配置的域名返回代理，其他请求强制直连。"""
        hostname = (urlparse(url).hostname or '').lower().rstrip('.')
        use_proxy = any(
            hostname == domain or hostname.endswith(f'.{domain}')
            for domain in self.proxy_domains
        )
        if self.proxy_enabled and use_proxy:
            return {'http': self.proxy_url, 'https': self.proxy_url}
        return {}

    def _get(self, url, **kwargs):
        return self.session.get(url, proxies=self._get_request_proxies(url), **kwargs)
        
    def load_existing_data(self, tag):
        """加载已保存的数据，用于去重"""
        self.processed_urls.clear()
        self.existing_data.clear()
        found = False
        try:
            for filepath in self._files_by_tag().get(tag, []):
                check_cancelled()
                found = True
                data = json.loads(Path(filepath).read_text(encoding='utf-8'))
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and item.get('title'):
                            record = {'title': item.get('title', ''), 'time': item.get('time', ''), 'url': item.get('url', '')}
                            self.existing_data.append(record); self.processed_urls.add(record['title'])
            
            print(f"已加载历史数据: {len(self.existing_data)} 条记录" if found else f"未找到 {tag} 的历史文件，将创建新文件")
            return found
        except Cancelled:
            raise
        except Exception as e:
            print(f"加载已有数据时出错: {e}")
            return False
    
    def load_all_existing_titles(self, only_others=False):
        """加载所有已存在的 JSON 文件中的标题，用于全局去重
        
        Args:
            only_others: 如果为True，只加载"其他"类型的标题
        """
        self.global_processed_titles.clear()
        for filepath in self._data_files():
            check_cancelled()
            filename = os.path.basename(filepath)
            tag_name = filename.replace('.json', '')

            # 如果只加载其他类型，检查是否在其他列表中
            if only_others and tag_name not in self.others_list:
                continue
            try:
                data = json.loads(Path(filepath).read_text(encoding='utf-8'))
                for item in data if isinstance(data, list) else []:
                    if item.get('title'): self.global_processed_titles.add(item['title'])
            except Cancelled:
                raise
            except Exception as e:
                print(f"加载 {filename} 时出错: {e}")

    def repair_existing_data(self, others, authors, agencies):
        """按分类优先级移除历史 JSON 中重复的图集。

        优先级固定为 others、authors、agencies；同一分类内遵循配置顺序，
        同一标签的历史输出则保留最早的文件。
        """
        category_order = [others, authors, agencies]
        tag_order = {
            tag: (category_index, tag_index)
            for category_index, tags in enumerate(category_order)
            for tag_index, tag in enumerate(tags)
        }
        data_files = sorted(
            self._data_files(),
            key=lambda path: (
                tag_order.get(os.path.splitext(os.path.basename(path))[0], (len(category_order), 0)),
                path,
            ),
        )
        seen_titles = set()
        removed_total = 0

        for filepath in data_files:
            check_cancelled()
            try:
                data = json.loads(Path(filepath).read_text(encoding='utf-8'))
                removed = 0
                unique = []
                for item in data if isinstance(data, list) else []:
                    title = item.get('title', '')
                    if not title:
                        continue
                    if title in seen_titles:
                        removed += 1
                    else:
                        seen_titles.add(title)
                        unique.append({'title': title, 'time': item.get('time', ''), 'url': item.get('url', '')})
                if removed:
                    write_text_atomic(filepath, json.dumps(unique, ensure_ascii=False, indent=2) + '\n')
                    removed_total += removed
                    print(f"修复 {filepath}: 移除 {removed} 条重复图集")
            except Cancelled:
                raise
            except Exception as error:
                print(f"修复 {filepath} 时出错: {error}")

        print(f"历史 JSON 去重完成：移除 {removed_total} 条，保留 {len(seen_titles)} 条唯一图集")
        return removed_total
    
    def get_page_articles(self, tag, page, skip_existing=True, skip_global=False):
        """获取某一页的所有文章链接。

        Returns ``None`` for a 404 (last page). Network/HTTP failures are
        retried and then raised as ``PageFetchError`` so a temporary error can
        never be mistaken for the end of the tag.
        """
        url = f"https://misskon.com/tag/{tag}/page/{page}/"
        last_error = None
        for attempt in range(1, REQUEST_ATTEMPTS + 1):
            check_cancelled()
            try:
                response = self._get(url, timeout=30)
                if response.status_code == 404:
                    return None  # 表示最后一页
                if response.status_code != 200:
                    raise PageFetchError(f"状态码 {response.status_code}")

                soup = BeautifulSoup(response.content, 'html.parser')
                articles = []

                # 查找所有文章
                post_listing = soup.find('div', class_='post-listing')
                if not post_listing:
                    return []

                article_items = post_listing.find_all('article', class_='item-list')
                for article in article_items:
                    title_tag = article.find('h2', class_='post-box-title')
                    if title_tag:
                        link_tag = title_tag.find('a')
                        if link_tag:
                            article_url = link_tag.get('href')
                            article_title = link_tag.get_text(strip=True)

                            # 检查是否已存在
                            if skip_existing:
                                if article_title in self.processed_urls:
                                    continue
                                if skip_global and article_title in self.global_processed_titles:
                                    continue

                            articles.append({
                                'title': article_title,
                                'url': article_url
                            })

                return articles
            except PageFetchError as error:
                last_error = error
            except requests.exceptions.RequestException as error:
                last_error = error
            if attempt < REQUEST_ATTEMPTS:
                delay = min(2 * attempt, 10)
                print(f"获取页面失败，{delay} 秒后重试 ({attempt}/{REQUEST_ATTEMPTS}): {url}: {last_error}")
                sleep_cancellable(delay)
        raise PageFetchError(f"获取页面失败: {url}: {last_error}")

    def get_download_links(self, article_url):
        """获取单个文章的所有绿色下载链接。

        A 404 means the article was removed (returns ``[]``). Any other failure
        is retried and then raised, so a failed page is not permanently saved
        as "no green download link".
        """
        last_error = None
        for attempt in range(1, REQUEST_ATTEMPTS + 1):
            check_cancelled()
            try:
                response = self._get(article_url, timeout=30)
                if response.status_code == 404:
                    return []
                if response.status_code != 200:
                    raise PageFetchError(f"状态码 {response.status_code}")

                soup = BeautifulSoup(response.content, 'html.parser')
                download_links = []

                # 查找所有 class="shortc-button" 的按钮
                download_buttons = soup.find_all('a', class_='shortc-button')
                for button in download_buttons:
                    href = button.get('href')
                    if not href:
                        continue
                    button_classes = button.get('class', [])
                    if any(cls in ('green', 'success', 'btn-success', 'button-green') for cls in button_classes):
                        download_links.append(href)

                # 如果通过 class 没有找到绿色按钮，尝试通过样式查找
                if not download_links:
                    for link in soup.find_all('a', href=True):
                        href = link.get('href')
                        if not href:
                            continue
                        style = (link.get('style') or '').lower()
                        if 'green' in style or '#00' in style or '#4caf50' in style:
                            download_links.append(href)
                            print(f"找到绿色样式链接: {href}")
                            continue
                        link_text = link.get_text(strip=True).lower()
                        if 'download' in link_text or '下载' in link_text:
                            parent = link.parent
                            if parent:
                                parent_classes = parent.get('class', [])
                                if any(cls in ('green', 'success', 'btn-success') for cls in parent_classes):
                                    download_links.append(href)
                                    print(f"找到父元素为绿色的下载链接: {href}")

                # 一个链接可能同时命中样式和父元素规则
                return list(dict.fromkeys(download_links))
            except PageFetchError as error:
                last_error = error
            except requests.exceptions.RequestException as error:
                last_error = error
            if attempt < REQUEST_ATTEMPTS:
                delay = min(2 * attempt, 10)
                print(f"获取文章失败，{delay} 秒后重试 ({attempt}/{REQUEST_ATTEMPTS}): {article_url}: {last_error}")
                sleep_cancellable(delay)
        raise PageFetchError(f"获取下载链接失败: {article_url}: {last_error}")

    def process_article(self, article, tag_type="other", skip_global=False):
        """处理单个文章，获取下载链接；网络失败时返回 ``None``（稍后重试）。"""
        title = article['title']
        url = article['url']
        try:
            download_links = self.get_download_links(url)
        except PageFetchError as error:
            print(f"文章暂时获取失败，本次跳过（下次会重试）: {title[:50]}... ({error})")
            return None

        current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        results = []
        for dl_link in download_links:
            if title not in self.processed_urls:
                if skip_global and title in self.global_processed_titles:
                    print(f"跳过已在其他文件中存在的标题: {title[:50]}...")
                    continue
                results.append({
                    'title': title,
                    'time': current_time,
                    'url': dl_link
                })
                # 标题唯一：同一文章只保留第一个绿色下载链接
                break
            else:
                print(f"跳过已存在的下载链接: {dl_link[:50]}...")

        if not download_links and title not in self.processed_urls:
            # Only a successfully fetched article with no green button gets the
            # sentinel; a failed request never reaches this point.
            if skip_global and title in self.global_processed_titles:
                print(f"跳过已在其他文件中存在的标题: {title[:50]}...")
            else:
                results.append({
                    'title': title,
                    'time': current_time,
                    'url': 'No green download link found'
                })

        return results

    def process_page(self, tag, page, tag_type="other", skip_global=False):
        """处理一页的所有文章，返回 ``(results, failures, article_count)``.

        ``article_count`` is the number of *new* articles seen on the page and
        lets the caller distinguish "end of tag" from "everything failed".
        """
        articles = self.get_page_articles(tag, page, True, skip_global)
        if articles is None:
            return None
        article_count = len(articles)
        if not article_count:
            return [], 0, 0

        all_results = []
        failures = 0
        pool = self.article_pool
        temporary = pool is None
        if temporary:
            pool = ThreadPoolExecutor(max_workers=ARTICLE_WORKERS)
        try:
            future_to_article = {
                pool.submit(self.process_article, article, tag_type, skip_global): article
                for article in articles
            }
            for future in as_completed(future_to_article):
                check_cancelled()
                try:
                    results = future.result()
                except Cancelled:
                    for pending in future_to_article:
                        pending.cancel()
                    raise
                except Exception as error:  # noqa: BLE001 - one article must not stop the page
                    failures += 1
                    print(f"处理文章时出错: {future_to_article[future]['title'][:50]}... ({error})")
                    continue
                if results is None:
                    failures += 1
                    continue
                all_results.extend(results)
                for result in results:
                    self.processed_urls.add(result['title'])
                print(f"处理完成: {future_to_article[future]['title'][:50]}...")
        finally:
            if temporary:
                pool.shutdown(wait=True)
        return all_results, failures, article_count

    def get_all_links(self, tag, tag_type="other", skip_global=False):
        """获取指定标签的所有下载链接（增量更新）。"""
        all_new_results = []
        page = 1

        type_names = {
            "other": "其他",
            "author": "作者",
            "agency": "机构"
        }
        type_name = type_names.get(tag_type, "其他")

        resume_until = self._resume_until(tag)
        print(f"开始获取{type_name} '{tag}' 的绿色下载链接...")
        if skip_global:
            print("  使用全局去重（跳过其他文件中已存在的标题）")
        if resume_until:
            print(f"  上次在第 {resume_until} 页有文章获取失败，本次会重新检查到该页")

        while True:
            check_cancelled()
            print(f"正在处理第 {page} 页...")
            try:
                page_data = self.process_page(tag, page, tag_type, skip_global)
            except PageFetchError as error:
                # Remember the page so the next run revisits it even though the
                # earlier pages are already complete and would normally stop
                # the incremental crawl at page 1.
                self._set_resume(tag, page)
                print(f"第 {page} 页获取失败，中止当前标签（下次从第 {page} 页继续）: {error}")
                break

            if page_data is None:
                self._clear_resume(tag)
                print(f"第 {page} 页不存在(404)，停止获取")
                break

            page_results, failures, article_count = page_data
            if failures:
                # Stop the tag so the failed articles are retried first next
                # run; results collected so far are still saved.
                self._set_resume(tag, page)
                if page_results:
                    all_new_results.extend(page_results)
                    print(f"第 {page} 页完成，新增 {len(page_results)} 条绿色下载链接")
                print(f"第 {page} 页有 {failures} 篇文章获取失败，保留已抓取结果，下次从该页重试")
                break

            if not page_results:
                if article_count == 0:
                    if page < resume_until:
                        print(f"第 {page} 页没有新文章，继续检查到上次失败的第 {resume_until} 页")
                        page += 1
                        sleep_cancellable(0.5)
                        continue
                    self._clear_resume(tag)
                    print(f"第 {page} 页没有新文章，停止获取")
                else:
                    print(f"第 {page} 页所有文章都已处理，停止获取")
                break

            all_new_results.extend(page_results)
            print(f"第 {page} 页完成，新增 {len(page_results)} 条绿色下载链接")
            if page >= resume_until:
                self._clear_resume(tag)
            page += 1
            sleep_cancellable(0.5)

        print(f"{type_name} '{tag}' 本次新增 {len(all_new_results)} 条绿色下载链接")
        return all_new_results

    def save_to_json(self, tag, new_data, tag_type="other"):
        """保存精简图集记录到 JSON 文件（原子写入）。"""
        filename = f"{tag}.json"
        filepath = self._current_filepath(tag)
        if new_data:
            # Only create the per-run output folder when it actually holds new
            # galleries; an empty run must not leave an empty timestamped folder.
            os.makedirs(self.run_output_dir, exist_ok=True)
            unique_data: dict[str, dict] = {}
            # The same tag may appear in more than one category; merge with the
            # file already written in this run instead of overwriting it.
            if os.path.exists(filepath):
                try:
                    existing = json.loads(Path(filepath).read_text(encoding='utf-8'))
                    for item in existing if isinstance(existing, list) else []:
                        if isinstance(item, dict) and item.get('title'):
                            unique_data[item['title']] = item
                except Exception as error:
                    print(f"读取本次输出失败，将重新写入: {filepath}: {error}")
            for item in new_data:
                if item.get('title'):
                    unique_data[item['title']] = {
                        'title': item['title'],
                        'time': item.get('time', datetime.now().strftime('%Y-%m-%d %H:%M:%S')),
                        'url': item.get('url', ''),
                    }
            all_data = sorted(unique_data.values(), key=lambda x: x['time'], reverse=True)
            write_text_atomic(filepath, json.dumps(all_data, ensure_ascii=False, indent=2) + '\n')
            self._register_data_file(filepath)
            print(f"数据已保存到: {filepath}")
            print(f"记录数: {len(all_data)}")
        else:
            print(f"没有新数据需要保存，文件 {filename} 保持不变")

        return filepath

    def _run_phase(self, title, tags, tag_type, only_others):
        print("\n" + "=" * 50)
        print(f"{title}：共 {len(tags)} 个标签")
        print("=" * 50)
        self.load_all_existing_titles(only_others=only_others)
        print(f"当前全局去重标题: {len(self.global_processed_titles)} 个")
        for index, tag in enumerate(tags, 1):
            check_cancelled()
            report_progress(index - 1, len(tags), f"{title} {index}/{len(tags)}: {tag}")
            try:
                self.load_existing_data(tag)
                new_data = self.get_all_links(tag, tag_type, skip_global=True)
                if new_data:
                    self.save_to_json(tag, new_data, tag_type)
                    self.global_processed_titles.update(item['title'] for item in new_data)
                else:
                    print(f"{title} '{tag}' 没有新链接需要添加")
            except Cancelled:
                raise
            except Exception as error:  # noqa: BLE001 - one tag must not stop the rest
                print(f"处理{title} '{tag}' 时出错: {error}")
        report_progress(len(tags), len(tags), f"{title}完成")

    def run(self, others, authors, agencies):
        """运行主程序"""
        os.makedirs(self.output_root, exist_ok=True)
        check_cancelled()
        self._load_resume_state()
        report_progress(0, 0, "修复历史重复…")
        # 先修复历史输出，确保后续增量抓取建立在唯一标题集合之上。
        self.repair_existing_data(others, authors, agencies)
        check_cancelled()
        self.run_output_dir = os.path.join(
            self.output_root, datetime.now().strftime('%Y%m%d_%H%M%S'))
        # 极短时间内重复启动时避免目录冲突
        suffix = 1
        base_dir = self.run_output_dir
        while os.path.exists(self.run_output_dir):
            self.run_output_dir = f"{base_dir}_{suffix}"
            suffix += 1
        # The folder is created lazily by save_to_json: a run that finds no new
        # galleries leaves no empty timestamped directory behind.
        print(f"本次运行输出目录: {self.run_output_dir}（仅在有新图集时创建）")
        self.others_list = others
        self.authors_list = authors

        self.article_pool = ThreadPoolExecutor(
            max_workers=ARTICLE_WORKERS, thread_name_prefix="article"
        )
        try:
            self._run_phase("第一阶段：其他", others, "other", True)
            check_cancelled()
            self._run_phase("第二阶段：作者", authors, "author", True)
            check_cancelled()
            self._run_phase("第三阶段：机构", agencies, "agency", False)
        finally:
            self.article_pool.shutdown(wait=True, cancel_futures=True)
            self.article_pool = None

        print("\n" + "=" * 50)
        print("所有任务完成！")
        print("=" * 50)

# 页面状态快照：同时覆盖 OUO 自身页面、跳转后的目的地页面和 Cloudflare 托管验证。
# 验证方框的检测与点击复用 lib/verification.py：Turnstile 挂载在封闭 shadow DOM 中，
# 无法用 Selenium 直接定位复选框，只能用真实鼠标点击宿主容器左侧的方框位置；
# MediaFire 页面上的「请验证您是真人」复选框同样需要真实鼠标事件。
_OUO_PAGE_STATE_JS = PAGE_VERIFICATION_JS + """
const verification = __readVerification();
const btn = document.querySelector('button#btn-main');
return Object.assign({}, verification, {
    btn: btn ? {text: (btn.innerText || '').trim(), disabled: !!btn.disabled,
                cls: (btn.className || '').toString(),
                visible: btn.offsetParent !== null} : null,
});
"""


def _read_ouo_state(driver: webdriver.Chrome) -> dict | None:
    try:
        return driver.execute_script(_OUO_PAGE_STATE_JS)
    except WebDriverException:
        return None


def _is_ouo_homepage(url: str) -> bool:
    """是否为 OUO 首页（验证通过后正常应回到短链页面，而非首页）。"""
    parsed = urlparse(url)
    if not is_ouo_url(url):
        return False
    return parsed.path.strip('/') == '' and not parsed.query


def _is_cloudflare_challenge(state: dict) -> bool:
    """是否为 Cloudflare 安全验证（托管挑战）页面。"""
    return is_cloudflare_challenge(state)


def _clean_destination_url(url: str) -> str:
    """去掉 Cloudflare 挑战临时参数，避免把带 __cf_chl 的地址写进 JSON。"""
    parsed = urlparse(url)
    if not parsed.query:
        return url
    query = parse_qsl(parsed.query, keep_blank_values=True)
    kept = [
        (key, value)
        for key, value in query
        if not key.lower().startswith('__cf_chl')
        and not (key.lower() == 'action' and value.lower() == 'check')
    ]
    if len(kept) == len(query):
        return url
    return urlunparse(parsed._replace(query=urlencode(kept)))


def _mediafire_destination_url(url: str) -> str | None:
    """Return the clean MediaFire file/folder URL if ``url`` is already one.

    OUO 的 Get Link 会跳到 ``mediafire.com/file/<id>?action=check``，随后
    MediaFire 再套一层 Cloudflare 挑战。文件 id 在 URL 里已经拿到，清理掉
    ``action=check`` / ``__cf_chl*`` 后就是最终链接，不必为了读它而反复过验证。
    """
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower()
    if host not in {'mediafire.com', 'www.mediafire.com'}:
        return None
    path = parsed.path.lower()
    if not (path.startswith('/file/') or path.startswith('/folder/')):
        return None
    return _clean_destination_url(url)


def _click_main_button(driver: webdriver.Chrome, expected_text: str) -> None:
    """点击 OUO 主按钮。广告 iframe 可能遮挡按钮，原生点击被拦截时退回 JS 点击。"""
    try:
        button = driver.find_element(By.CSS_SELECTOR, 'button#btn-main')
        try:
            button.click()
        except WebDriverException:
            driver.execute_script('arguments[0].click();', button)
    except WebDriverException:
        # 页面刚好跳转导致按钮失效，下一轮循环会重新读取页面状态
        pass


def resolve_single_url(url: str, visible: bool = False) -> str:
    """通过 OUO 正常浏览器流程解析一个短链接。

    自动处理三类页面：
    1. Cloudflare 托管验证页：用真实鼠标点击 Turnstile 方框，必要时重试；
    2. OUO 入口页：点击 "I'm a human"；
    3. OUO 倒计时页：点击 "Get Link"，随后等待跳转到真实目标。
    """
    options = Options()
    options.binary_location = str(CHROME)
    options.page_load_strategy = 'eager'
    options.add_argument('--disable-notifications')
    options.add_argument('--disable-logging')
    options.add_argument('--log-level=3')
    options.add_argument('--window-size=1280,900')
    # 去掉自动化标记，避免 Cloudflare 一上来就要求交互验证。
    options.add_argument('--disable-blink-features=AutomationControlled')
    options.add_experimental_option('excludeSwitches', ['enable-automation'])
    options.add_experimental_option('useAutomationExtension', False)
    if not visible:
        options.add_argument('--window-position=-32000,-32000')

    check_cancelled()
    driver = webdriver.Chrome(
        service=Service(str(CHROMEDRIVER), log_output=os.devnull), options=options
    )
    try:
        try:
            driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {
                'source': "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            })
        except WebDriverException:
            pass
        driver.set_page_load_timeout(20)
        try:
            driver.get(url)
        except WebDriverException:
            driver.execute_script('window.stop();')

        # 整个解析流程的总时限（含 Cloudflare 验证等待）
        overall_deadline = time.time() + 150
        last_click_at = 0.0
        last_action = ''
        click_count = 0
        last_click_url = url
        blank_since: float | None = None
        challenge_since: float | None = None
        last_target_at = 0.0
        manual_hint_shown = False
        captcha_deadline: float | None = None
        destination_clean_since: float | None = None
        while time.time() < overall_deadline:
            check_cancelled()
            state = _read_ouo_state(driver)
            if state is None:
                sleep_cancellable(0.5)
                continue

            current_url = state.get('url') or ''
            if current_url.startswith(('chrome-error://', 'about:', 'data:')):
                raise RuntimeError(f'页面加载失败（浏览器错误页）: {current_url}')
            title_lower = (state.get('title') or '').lower()
            if 'whoops' in title_lower or 'there was an error' in title_lower:
                raise RuntimeError(
                    f'OUO 页面报错: {state.get("title")!r}（当前URL: {current_url}）'
                )
            destination = current_url != url and not is_ouo_url(current_url)
            if is_ouo_url(current_url) and _is_ouo_homepage(current_url):
                raise RuntimeError(f'OUO 验证通过后跳回了首页（可能触发了频率限制）: {current_url}')
            if destination:
                mediafire_url = _mediafire_destination_url(current_url)
                if mediafire_url:
                    # MediaFire 的 action=check 验证只是它的中转流程，最终文件
                    # 地址已经确定；直接返回干净地址，省掉一整轮 Cloudflare 等待。
                    return mediafire_url

            target = state.get('target')
            if target or _is_cloudflare_challenge(state):
                # 验证方框出现在 OUO 自身的 Cloudflare 挑战页或其它中转页时，
                # 不能提前返回地址，必须先用真实鼠标事件点击方框并等待验证结束。
                # （MediaFire 文件页地址已在上面直接返回，不会走到这里。）
                destination_clean_since = None
                blank_since = None
                if target:
                    now = time.time()
                    last_target_at = now
                    if challenge_since is None:
                        challenge_since = now
                    if time.time() - last_click_at > 4:
                        print('      检测到人机验证，自动点击验证方框…')
                        click_verification_box(driver, target)
                        last_click_at = now
                        last_action = 'verification checkbox'
                        click_count += 1
                    if now - challenge_since > 40:
                        # 验证持续无进展（并发挑战或网络原因）时刷新一次，换一个新挑战。
                        print('      验证持续无进展，刷新页面重试…')
                        try:
                            driver.refresh()
                        except WebDriverException:
                            driver.execute_script('window.stop();')
                        challenge_since = None
                        last_target_at = 0.0
                        last_click_at = 0.0
                    sleep_cancellable(0.4)
                    continue
                challenge_since = None
                if visible and (state.get('turnstile') or state.get('checkboxPresent')):
                    if not manual_hint_shown:
                        manual_hint_shown = True
                        print('      Cloudflare 验证需要人工处理，请在 Chrome 窗口中完成验证…')
                    if captcha_deadline is None:
                        captcha_deadline = time.time() + 120
                    if time.time() > captcha_deadline:
                        raise RuntimeError('Cloudflare 人机验证等待超时')
                else:
                    # 验证页暂时没有可点击控件（如 "Just a moment..." 空白页）：
                    # 持续无进展时刷新一次，重新获取挑战。刚点掉方框后页面
                    # 可能还在跳转（标题仍是“请稍候…”），要给跳转留足时间，
                    # 不能在 15 秒时刷新把刚通过的验证又重置掉。
                    if blank_since is None:
                        blank_since = time.time()
                    elif time.time() - max(blank_since, last_target_at) > 20:
                        print('      验证页长时间没有跳转，刷新页面重试…')
                        try:
                            driver.refresh()
                        except WebDriverException:
                            driver.execute_script('window.stop();')
                        blank_since = time.time()
                        last_target_at = 0.0
                sleep_cancellable(0.4)
                continue

            blank_since = None
            if destination:
                # 等目的地页面加载完成并确认没有延迟出现的验证方框后再返回。
                # MediaFire 文件页常因广告/统计请求挂起而一直停在 interactive，
                # 不能要求 readyState 必须为 complete，否则会一直等到总超时。
                if state.get('readyState') not in ('interactive', 'complete'):
                    destination_clean_since = None
                elif destination_clean_since is None:
                    destination_clean_since = time.time()
                elif time.time() - destination_clean_since >= 0.8:
                    return _clean_destination_url(current_url)
                sleep_cancellable(0.3)
                continue
            destination_clean_since = None

            button = state.get('btn')
            if button and button.get('visible') and button.get('text'):
                text = button['text'].strip()
                folded = text.casefold()
                classes = (button.get('cls') or '').split()
                ready = not button.get('disabled') and 'disabled' not in classes
                # 页面跳转后（如 /go/<id>）允许立即点击，不必等待同一页面的防连点间隔
                same_page = current_url == last_click_url
                if ready and folded == "i'm a human":
                    if not same_page or time.time() - last_click_at > 3:
                        _click_main_button(driver, text)
                        last_click_at = time.time()
                        last_click_url = current_url
                        last_action = text
                        click_count += 1
                elif ready and folded == 'get link':
                    if not same_page or time.time() - last_click_at > 1.5:
                        _click_main_button(driver, text)
                        last_click_at = time.time()
                        last_click_url = current_url
                        last_action = text
                        click_count += 1
            sleep_cancellable(0.4)

        raise RuntimeError(
            f'页面未跳转到真实目标，当前URL: {driver.current_url}，'
            f'标题: {driver.title!r}，最后操作: {last_action!r}（{click_count} 次点击）'
        )
    finally:
        driver.quit()


def resolve_with_retry(url: str, visible: bool = False) -> Tuple[str, int]:
    url = normalize_ouo_url(url)
    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        check_cancelled()
        try:
            if attempt > 1:
                print(f'      重试 {attempt}/{MAX_RETRIES}...')
                sleep_cancellable(2)
            return resolve_single_url(url, visible), attempt
        except Cancelled:
            raise
        except Exception as error:
            last_error = error
            print(f'      第 {attempt}/{MAX_RETRIES} 次解析失败: {error}')
    raise RuntimeError(f'解析失败，已重试 {MAX_RETRIES} 次: {last_error}')


def find_json_files(output_dir: Path) -> List[Path]:
    return list(output_dir.rglob('*.json'))


def replace_ouo_link(file_path: Path, original_url: str, real_url: str) -> bool:
    with file_lock:
        try:
            data = json.loads(file_path.read_text(encoding='utf-8'))
            changed = False
            for item in data if isinstance(data, list) else []:
                if item.get('url') == original_url:
                    item['url'] = real_url; changed = True
            if changed:
                write_text_atomic(file_path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')
            return changed
        except Exception as error:
            print(f'      更新文件失败 {file_path}: {error}')
            return False


def process_all_json_files(output_dir: Path, visible: bool = False,
                           max_workers: int = 7, max_links: int | None = None) -> None:
    if max_workers < 1:
        raise ValueError('解析并发必须大于等于 1')
    json_files = find_json_files(output_dir)
    link_to_files: Dict[str, List[Tuple[Path, str]]] = {}
    for file_path in json_files:
        check_cancelled()
        try:
            data = json.loads(file_path.read_text(encoding='utf-8'))
            for item in data if isinstance(data, list) else []:
                url = item.get('url', '')
                if is_ouo_url(url):
                    normalized_url = normalize_ouo_url(url)
                    link_to_files.setdefault(normalized_url, []).append((file_path, url))
        except Exception as error:
            print(f'读取文件失败 {file_path}: {error}')

    links = list(link_to_files.items())
    if max_links is not None:
        links = links[:max_links]
    total = len(links)
    print(f'自动解析阶段发现 {total} 个 OUO 链接')
    if not links:
        return

    def worker(item: tuple[str, List[Tuple[Path, str]]]) -> bool:
        check_cancelled()
        url, file_refs = item
        try:
            real_url, attempts = resolve_with_retry(url, visible)
            updated = 0
            for path, original_url in file_refs:
                if replace_ouo_link(path, original_url, real_url):
                    updated += 1
            print(f'解析成功 ({attempts} 次尝试，更新 {updated} 个文件): {real_url}')
            return True
        except Cancelled:
            raise
        except Exception as error:
            print(f'解析失败 {url}: {error}')
            return False

    results: list[bool] = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(worker, item): item for item in links}
        try:
            for done, future in enumerate(as_completed(futures), 1):
                check_cancelled()
                results.append(future.result())
                report_progress(done, total, f"解析 OUO 链接 {done}/{total}")
        except Cancelled:
            for future in futures:
                future.cancel()
            raise
    print(f'自动解析完成: 成功 {sum(results)}，失败 {len(results) - sum(results)}')

def check_json_status(output_dir: Path) -> None:
    """只统计输出目录中仍待解析的 OUO 链接。"""
    total = 0
    for file_path in find_json_files(output_dir):
        try:
            data = json.loads(file_path.read_text(encoding='utf-8'))
            count = sum(is_ouo_url(item.get('url', '')) for item in data if isinstance(item, dict))
            if count:
                print(f'{file_path}: {count} 个链接待解析')
                total += count
        except Exception as error:
            print(f'读取文件失败 {file_path}: {error}')
    print(f'待解析 OUO 链接总数: {total}')


def execute(args) -> None:
    """Run the collection / resolution pipeline described by ``args``.

    Entry point used by the GUI. ``args`` is an ``argparse.Namespace``-compatible
    object with fields: ``config``, ``visible``, ``workers``, ``max_links``,
    ``max_retries``, ``output_dir``, ``check_only``, ``repair_existing``, ``url``.
    """
    global MAX_RETRIES
    if args.max_retries is None or int(args.max_retries) < 1:
        raise ValueError('重试次数必须大于等于 1')
    if args.workers is not None and int(args.workers) < 1:
        raise ValueError('解析并发必须大于等于 1')
    if args.max_links is not None and int(args.max_links) < 0:
        raise ValueError('最多解析数量不能为负数')
    MAX_RETRIES = int(args.max_retries)
    check_cancelled()

    output_dir = project_path(args.output_dir or 'output')

    if args.url:
        if not is_ouo_url(args.url):
            raise ValueError('请填写 ouo.io / ouo.press 短链接')
        print(f'开始解析: {args.url}')
        real_url = resolve_with_retry(args.url, args.visible)[0]
        print(f'解析结果: {real_url}')
        return

    if args.check_only:
        # Only resolve the links that still point at an OUO short URL; links that
        # were already rewritten by an earlier run are left untouched.
        if not output_dir.is_dir():
            raise FileNotFoundError(f'输出目录不存在: {output_dir}')
        downloader = MissKONDownloader()
        downloader.output_root = str(output_dir)
        downloader.load_config(args.config)
        workers = args.workers if args.workers is not None else downloader.link_workers
        check_json_status(output_dir)
        print('\n开始解析待解析链接...')
        process_all_json_files(output_dir, args.visible, workers, args.max_links)
        return

    downloader = MissKONDownloader()
    downloader.output_root = str(output_dir)
    others, authors, agencies = downloader.load_config(args.config)
    if args.repair_existing:
        report_progress(0, 0, '修复历史重复…')
        downloader.repair_existing_data(others, authors, agencies)
        return
    print('加载配置成功!')
    print(f'其他类型: {others}')
    print(f'作者列表: {authors}')
    print(f'机构列表: {agencies}')
    report_progress(0, 0, '开始采集…')
    downloader.run(others, authors, agencies)
    check_cancelled()

    print('\n采集阶段完成，开始自动执行 OUO 链接解析阶段...')
    workers = args.workers if args.workers is not None else downloader.link_workers
    print(f'OUO 解析并发数: {workers}')
    process_all_json_files(output_dir, args.visible, workers, args.max_links)
