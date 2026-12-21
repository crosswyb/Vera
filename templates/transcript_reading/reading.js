(() => {
  'use strict';
  const panel = document.getElementById('find-panel');
  const input = document.getElementById('find-text');
  const status = document.getElementById('find-status');
  const previous = document.getElementById('find-previous');
  const next = document.getElementById('find-next');
  const clear = document.getElementById('find-clear');
  const targets = Array.from(document.querySelectorAll('article .utterance, article .reading-clock time'),
    node => ({ node, text: node.textContent }));
  // ASCII case folding keeps character offsets intact; Chinese and punctuation are literal.
  const folded = text => text.replace(/[A-Z]/g, letter => letter.toLowerCase());
  for (const target of targets) target.folded = folded(target.text);
  const modified = new Set();
  let hits = [];
  let current = -1;
  let composing = false;
  const emptyStatus = '查找正文、补充内容和显示的时间。';

  function restoreText() {
    for (const target of modified) {
      target.node.replaceChildren(document.createTextNode(target.text));
    }
    modified.clear();
    hits = [];
    current = -1;
  }

  function search() {
    restoreText();
    const query = folded(input.value.trim());
    clear.disabled = !input.value;
    if (!query) {
      previous.disabled = next.disabled = true;
      status.textContent = emptyStatus;
      return;
    }
    for (const target of targets) {
      let start = target.folded.indexOf(query);
      if (start < 0) continue;
      const fragment = document.createDocumentFragment();
      let last = 0;
      while (start >= 0) {
        const end = start + query.length;
        fragment.append(document.createTextNode(target.text.slice(last, start)));
        const highlight = document.createElement('mark');
        highlight.className = 'find-hit';
        highlight.textContent = target.text.slice(start, end);
        fragment.append(highlight);
        hits.push(highlight);
        last = end;
        start = target.folded.indexOf(query, last);
      }
      fragment.append(document.createTextNode(target.text.slice(last)));
      target.node.replaceChildren(fragment);
      modified.add(target);
    }
    previous.disabled = next.disabled = !hits.length;
    status.textContent = hits.length ? `共 ${hits.length} 处 · 回车定位` : '未找到匹配。';
  }

  function move(delta) {
    if (!hits.length) return;
    if (current >= 0) hits[current].classList.remove('find-current');
    current = current < 0
      ? (delta > 0 ? 0 : hits.length - 1)
      : (current + delta + hits.length) % hits.length;
    const hit = hits[current];
    hit.classList.add('find-current');
    hit.scrollIntoView({ block: 'center', inline: 'nearest' });
    status.textContent = `第 ${current + 1} / ${hits.length} 处`;
  }

  function reset() {
    input.value = '';
    search();
    input.focus({ preventScroll: true });
  }

  input.addEventListener('compositionstart', () => { composing = true; });
  input.addEventListener('compositionend', () => { composing = false; search(); });
  input.addEventListener('input', event => {
    if (!composing && !event.isComposing) search();
  });
  input.addEventListener('keydown', event => {
    if (composing || event.isComposing) return;
    if (event.key === 'Enter') {
      event.preventDefault();
      move(event.shiftKey ? -1 : 1);
    } else if (event.key === 'Escape' && input.value) {
      event.preventDefault();
      reset();
    }
  });
  previous.addEventListener('click', () => move(-1));
  next.addEventListener('click', () => move(1));
  clear.addEventListener('click', reset);
  panel.hidden = false;
})();
