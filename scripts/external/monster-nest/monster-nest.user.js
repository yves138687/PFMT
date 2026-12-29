// ==UserScript==
// @name         保存帖子为 Markdown（Monster Nest）
// @namespace    https://tampermonkey.net/
// @version      4.4.0
// @description  导出首帖为 Markdown 和本地配图，可直接导入 PFMT
// @match        https://monster-nest.com/*
// @grant        GM_xmlhttpRequest
// @connect      *
// @run-at       document-idle
// @noframes
// ==/UserScript==

(() => {
  'use strict';

  // 按实际模板识别，电脑也可能打开手机版。免费段的 postmessage ID 与楼层 ID 可能不同。
  const mobile = document.querySelector('.viewthread .plc[id^="pid"] .pi');
  function postTitle() {
    if (mobile) {
      const title = document.querySelector('.viewthread .view_tit')?.cloneNode(true);
      title?.querySelectorAll('em, .mntm-native-tag-hidden, [hidden], script, style').forEach(el => el.remove());
      if (title?.textContent.trim()) return title.textContent.trim();
    }
    return document.querySelector('#thread_subject')?.textContent.trim()
      || document.querySelector('h1')?.textContent.trim() || document.title || '未命名帖子';
  }

  function firstPost() {
    if (mobile) {
      // 只收集楼主正文，保留并列的免费区和已解锁区，不回退到回复。
      const first = document.querySelector('.viewthread .plc[id^="pid"] > .pi.pione');
      return first ? [...first.querySelectorAll(':scope > .message')] : [];
    }
    const list = document.querySelector('#postlist') || document;
    const marked = list.querySelector('table[id^="pid"][first="1"], [id^="post_"][first="1"]');

    // 翻页或只看某条回复时，不能把当前页第一条回复当作正文。
    const page = document.querySelector('.pg strong')?.textContent.trim()
      || new URL(location.href).searchParams.get('page')
      || location.pathname.match(/thread-\d+-(\d+)-/)?.[1];
    if (!marked && Number(page) > 1) return null;
    const post = marked || Array.from(list.querySelectorAll('div[id^="post_"],table[id^="pid"]'))
      .find(el => /^(post_|pid)\d+$/.test(el.id));
    if (post?.matches('[first="0"]') || post?.querySelector('table[first="0"]')) return null;
    const floor = post?.querySelector('[id^="postnum"]')?.textContent.trim();
    if (floor && !/^(楼主|樓主|1\s*#?|1楼|1樓)$/.test(floor)) return null;
    // 同一楼层可能有多个并列的免费段、正文表格和已解锁段。只遍历最外层一次。
    const scope = post || list;
    const body = '[id^="postmessage_"], .t_f, .free, .locked';
    if (!post) {
      const first = scope.querySelector('[id^="postmessage_"], .t_f, .pcb');
      if (!first) return [];
      return [first.closest('.pct') || first.closest('.pcb') || first];
    }
    const sections = [...scope.querySelectorAll('.pct, .pcb, ' + body)];
    const roots = new Set(sections);
    return sections.filter(el => {
      for (let p = el.parentElement; p && p !== scope; p = p.parentElement) {
        if (roots.has(p)) return false;
      }
      return true;
    });
  }

  function cleanPost(roots) {
    const copy = document.createElement('div');
    const skip = 'script,style,noscript,template,[hidden],[aria-hidden="true" i],' +
      '[class*="jammer" i],[id*="jammer" i],.sign,.avatar,.ad,.aimg_tip,.tip_4,' +
      '.showmenu,.pob,.manage,.po.hin,.copycode,.attach_nopermission,.status,' +
      '.pstatus,.attachlist,.pattl,.ratl,.po.pbn,.psth,.attachpay,form,button';
    let removed = 0;
    function excluded(el) {
      if (el.matches(skip)) return true;
      if (mobile && (el.matches('.mntm-view-tag-card, .mntm-thread-tags, .viewpay, .authi, .threadlist_foot') ||
          (el.matches('.locked') && el.querySelector('.viewpay') &&
           !el.querySelector('.t_f, [id^="postmessage_"], .free, img')))) return true;
      // 免费段也可能使用 quote/blockquote 排版，仅跳过带引用来源的回帖。
      if (el.matches('.quote,blockquote') &&
          el.querySelector('cite, a[href*="goto=findpost"], .quote_author')) return true;
      const style = getComputedStyle(el);
      return style.display === 'none' || ['hidden', 'collapse'].includes(style.visibility) ||
        style.opacity === '0' || style.contentVisibility === 'hidden';
    }
    // 在原页面判断样式，脱离页面的克隆节点无法匹配论坛的外部样式表。
    function append(node, parent) {
      if (node.nodeType === Node.TEXT_NODE) {
        parent.append(node.data);
      } else if (node.nodeType === Node.ELEMENT_NODE) {
        if (excluded(node)) { removed++; return; }
        const target = node.cloneNode(false);
        parent.append(target);
        for (const child of node.childNodes) append(child, target);
      }
    }
    for (const root of roots) {
      let ancestor = root.parentElement;
      while (ancestor && (ancestor.matches('form') || !excluded(ancestor))) ancestor = ancestor.parentElement;
      if (ancestor) continue;
      append(root, copy);
      copy.append('\n');
    }
    console.info('[MN] 首帖候选区域', roots.length, '过滤节点', removed);
    return copy;
  }

  function imageUrl(img) {
    if (img.matches('[smilieid], .smiley, .emoji, .avatar, [role="presentation"]')) return;
    for (const key of ['file', 'data-original', 'data-src', 'zoomfile', 'src']) {
      const value = img.getAttribute(key)?.trim();
      if (!value) continue;
      let url;
      try { url = new URL(value, document.baseURI); } catch { continue; }
      if (!/^https?:$/.test(url.protocol)) continue;
      if (/\/(?:static\/image\/(?:smiley|common|filetype)|avatars?|smilies)\/|\/(?:loading|blank|none|spacer)\.gif$|\/avatar\.php$/i.test(url.pathname)) continue;
      return url.href;
    }
  }

  async function fetchImage(url) {
    let abort;
    const request = new Promise((resolve, reject) => {
      if (new URL(url).origin === location.origin) {
        const controller = new AbortController();
        abort = () => controller.abort();
        fetch(url, { signal: controller.signal, credentials: 'same-origin' })
          .then(response => {
            if (!response.ok) throw new Error('HTTP ' + response.status);
            return response.arrayBuffer();
          }).then(resolve, reject);
        return;
      }
      const request = GM_xmlhttpRequest({
        method: 'GET', url, responseType: 'arraybuffer', anonymous: true,
        onload: res => res.status === 200 ? resolve(res.response) : reject(new Error('HTTP ' + res.status)),
        onerror: () => reject(new Error('跨域请求失败，请检查油猴授权')),
        onabort: () => reject(new Error('请求取消')),
        ontimeout: () => reject(new Error('请求超时'))
      });
      abort = () => request?.abort?.();
    });
    // 部分油猴环境没有触发 ontimeout，独立计时让队列继续。
    let timer;
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(() => {
        reject(new Error('等待超过 15 秒'));
        abort?.();
      }, 15000);
    });
    try {
      const data = new Uint8Array(await Promise.race([request, timeout]));
      const head = String.fromCharCode(...data.subarray(0, 16));
      const ext = [
        [/^\xff\xd8\xff/, 'jpg'], [/^\x89PNG\r\n\x1a\n/, 'png'], [/^GIF8[79]a/, 'gif'],
        [/^RIFF....WEBP/s, 'webp'], [/^....ftypavi[fs]/s, 'avif'], [/^BM/, 'bmp'],
        [/^....ftyphei[cs]/s, 'heic'], [/^(II\x2a\x00|MM\x00\x2a)/, 'tiff']
      ].find(([pattern]) => pattern.test(head))?.[1];
      if (!ext) throw new Error('响应为空、不是图片或格式不支持');
      return { data, ext };
    } finally {
      clearTimeout(timer);
    }
  }

  // 图片已经压缩，直接写入标准 ZIP（STORE），不依赖跨窗口消息调度。
  async function pack(files) {
    const encoder = new TextEncoder();
    const chunks = [], directory = [];
    const total = files.reduce((sum, file) => sum + file.data.length, 0);
    console.info('[MN] 开始打包', files.length, '个文件', total, '字节');
    if (files.length > 1000 || total > 200 * 1024 * 1024) {
      throw new Error('超过 PFMT 导入限制（1000 项或 200 MB）');
    }
    const table = Uint32Array.from({ length: 256 }, (_, n) => {
      for (let i = 0; i < 8; i++) n = (n >>> 1) ^ ((n & 1) ? 0xedb88320 : 0);
      return n;
    });
    const now = new Date();
    const time = (now.getHours() << 11) | (now.getMinutes() << 5) | (now.getSeconds() >> 1);
    const date = ((now.getFullYear() - 1980) << 9) | ((now.getMonth() + 1) << 5) | now.getDate();
    let offset = 0, directorySize = 0, done = 0, last = performance.now();
    for (const { path, data } of files) {
      const name = encoder.encode(path);
      let crc = -1;
      for (let start = 0; start < data.length; start += 524288) {
        const end = Math.min(start + 524288, data.length);
        for (let i = start; i < end; i++) crc = (crc >>> 8) ^ table[(crc ^ data[i]) & 255];
        done += end - start;
        if (performance.now() - last > 40) {
          button.textContent = '打包 ' + Math.floor(done * 100 / total) + '%';
          await new Promise(resolve => setTimeout(resolve, 0));
          last = performance.now();
        }
      }
      const header = new DataView(new ArrayBuffer(30));
      header.setUint32(0, 0x04034b50, true);
      header.setUint16(4, 20, true);
      header.setUint16(6, 0x800, true); // UTF-8 文件名
      header.setUint16(10, time, true);
      header.setUint16(12, date, true);
      header.setUint32(14, ~crc, true);
      header.setUint32(18, data.length, true);
      header.setUint32(22, data.length, true);
      header.setUint16(26, name.length, true);
      chunks.push(header, name, data);

      const entry = new DataView(new ArrayBuffer(46));
      entry.setUint32(0, 0x02014b50, true);
      entry.setUint16(4, 20, true);
      new Uint8Array(entry.buffer, 6, 26).set(new Uint8Array(header.buffer, 4));
      entry.setUint32(42, offset, true);
      directory.push(entry, name);
      directorySize += entry.byteLength + name.length;
      offset += header.byteLength + name.length + data.length;
    }
    const end = new DataView(new ArrayBuffer(22));
    end.setUint32(0, 0x06054b50, true);
    end.setUint16(8, files.length, true);
    end.setUint16(10, files.length, true);
    end.setUint32(12, directorySize, true);
    end.setUint32(16, offset, true);
    const blob = new Blob([...chunks, ...directory, end], { type: 'application/zip' });
    console.info('[MN] 打包完成', blob.size, '字节');
    return blob;
  }

  let clearDownload;
  function download(blob, name) {
    clearDownload?.();
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = name;
    link.textContent = '未下载？点击保存';
    link.style.cssText = 'position:fixed;bottom:76px;right:24px;z-index:2147483647;background:white;color:#1677ff;padding:8px';
    document.body.append(link);
    const timer = setTimeout(() => clearDownload(), 120000);
    clearDownload = () => {
      clearTimeout(timer);
      link.remove();
      URL.revokeObjectURL(link.href);
    };
    console.info('[MN] 正在触发浏览器下载，手动保存链接保留 2 分钟');
    link.click();
  }

  function literal(text) {
    return text.replace(/[\\*_[\]<>#|!~&+.-]/g, '\\$&').replace(/\x60/g, '\\\x60');
  }

  async function save() {
    const roots = firstPost();
    if (!roots?.length) throw new Error('未找到首帖正文，请打开帖子第一页。');
    const title = postTitle();
    const name = title.replace(/[\\/:*?"<>|\x00-\x1f]/g, '_').slice(0, 100).replace(/[. ]+$/, '') || '帖子';
    const copy = cleanPost(roots);

    // 先转义帖子原文，避免把作者手写的 Markdown 示例误当成待导入图片。
    const walker = document.createTreeWalker(copy, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) walker.currentNode.data = literal(walker.currentNode.data);
    const images = new Map();
    for (const img of copy.querySelectorAll('img')) {
      const url = imageUrl(img);
      if (!url) { img.remove(); continue; }
      if (!images.has(url)) images.set(url, []);
      images.get(url).push(img);
    }

    const files = [];
    let completed = 0, failed = 0;
    const queue = images.entries();
    let next = 0;
    async function saveImage(url, nodes, index) {
      let label;
      try {
        const { data, ext } = await fetchImage(url);
        const path = 'images/' + String(index).padStart(3, '0') + '.' + ext;
        files.push({ path, data });
        label = '![图片' + index + '](' + path + ')';
      } catch (error) {
        failed++;
        console.warn('[MN] 图片 ' + index + ' · ' + new URL(url).host, error.message);
        label = '图片' + index + '下载失败 <' + url + '>';
      }
      for (const img of nodes) img.replaceWith('\n' + label + '\n');
      button.textContent = '已处理 ' + (++completed) + '/' + images.size + ' · 失败 ' + failed;
    }
    if (images.size) {
      button.textContent = '已处理 0/' + images.size;
      await Promise.all(Array.from({ length: Math.min(images.size, 3) }, async () => {
        for (const [url, nodes] of queue) await saveImage(url, nodes, ++next);
      }));
      console.info('[MN] 图片处理完成', completed, '失败', failed);
      button.textContent = '整理正文…';
    }

    copy.querySelectorAll('br').forEach(el => el.replaceWith('\n'));
    copy.querySelectorAll('p,div,section,blockquote,li,tr,h1,h2,h3,pre').forEach(el => {
      el.before('\n');
      el.after('\n');
    });
    const text = copy.textContent.split('\n').map(line => line.trim()).filter(Boolean).join('\n');
    if (!text) throw new Error('首帖中没有可保存的文字或图片。');
    const markdown = '# ' + literal(title.trim()) + '\n\n' + text.replace(/\n/g, '\n\n');
    if (!images.size) return download(new Blob([markdown], { type: 'text/markdown;charset=utf-8' }), name + '.md');
    button.textContent = '打包 0%';
    files.unshift({ path: name + '.md', data: new TextEncoder().encode(markdown) });
    download(await pack(files), name + '.zip');
    if (failed) alert(failed + ' 张图片下载失败，原链接已保留在正文中。');
  }

  if (!mobile && !document.querySelector('#thread_subject, [id^="postmessage_"], .pcb .t_f')) return;
  const button = document.createElement('button');
  button.textContent = '保存正文和图片';
  button.style.cssText = 'position:fixed;right:24px;bottom:24px;z-index:2147483647;padding:10px 16px;border:0;border-radius:8px;background:#1677ff;color:white;cursor:pointer';
  if (mobile) button.style.bottom = 'calc(68px + env(safe-area-inset-bottom, 0px))';
  button.onclick = async () => {
    button.disabled = true;
    try { await save(); }
    catch (error) { console.error('[MN] 保存失败', error); alert(error.message || '保存失败'); }
    finally {
      button.disabled = false;
      button.textContent = '保存正文和图片';
    }
  };
  document.body.append(button);
})();
