(() => {
  'use strict';
  const panel = document.getElementById('find-panel');
  const input = document.getElementById('find-text');
  const status = document.getElementById('find-status');
  const previous = document.getElementById('find-previous');
  const next = document.getElementById('find-next');
  const clear = document.getElementById('find-clear');
  // ASCII case folding keeps character offsets intact; Chinese and punctuation are literal.
  const folded = text => text.replace(/[A-Z]/g, letter => letter.toLowerCase());
  const useHighlights =
    typeof CSS !== 'undefined' &&
    Boolean(CSS.highlights) &&
    typeof Highlight === 'function' &&
    typeof StaticRange === 'function';
  let targets = null;
  const modified = new Set();
  let hits = [];
  let current = -1;
  let composing = false;
  const emptyStatus = '查找正文、补充内容和显示的时间。';

  function ensureTargets() {
    if (targets) return targets;
    const nodes = document.querySelectorAll('article .utterance, article .reading-clock time');
    targets = new Array(nodes.length);
    for (let i = 0; i < nodes.length; i++) {
      const node = nodes[i];
      const text = node.textContent || '';
      const textNode = node.childNodes.length === 1 && node.firstChild.nodeType === 3 ? node.firstChild : null;
      targets[i] = { node, textNode, text, folded: folded(text) };
    }
    return targets;
  }

  function restoreText() {
    if (useHighlights) {
      CSS.highlights.delete('reading-match');
      CSS.highlights.delete('reading-match-active');
    } else if (modified.size) {
      for (const target of modified) {
        target.node.replaceChildren(document.createTextNode(target.text));
      }
      modified.clear();
    }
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
    const list = ensureTargets();
    if (useHighlights) {
      let matchHighlight = null;
      for (let i = 0; i < list.length; i++) {
        const target = list[i];
        let start = target.folded.indexOf(query);
        if (start < 0) continue;
        let textNode = target.textNode;
        if (!textNode) {
          if (target.node.childNodes.length !== 1 || target.node.firstChild.nodeType !== 3) {
            target.node.replaceChildren(document.createTextNode(target.text));
          }
          textNode = target.textNode = target.node.firstChild;
          if (!textNode) continue;
        }
        if (!matchHighlight) {
          matchHighlight = new Highlight();
          matchHighlight.priority = 0;
        }
        while (start >= 0) {
          const end = start + query.length;
          const range = new StaticRange({
            startContainer: textNode,
            startOffset: start,
            endContainer: textNode,
            endOffset: end,
          });
          matchHighlight.add(range);
          hits.push({ range, node: target.node, textNode, start, end });
          start = target.folded.indexOf(query, end);
        }
      }
      if (matchHighlight) {
        CSS.highlights.set('reading-match', matchHighlight);
      }
    } else {
      for (let i = 0; i < list.length; i++) {
        const target = list[i];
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
    }
    previous.disabled = next.disabled = !hits.length;
    status.textContent = hits.length ? `共 ${hits.length} 处 · 回车定位` : '未找到匹配。';
  }

  function scrollRangeIntoCenter(hit) {
    try {
      const range = document.createRange();
      range.setStart(hit.textNode, hit.start);
      range.setEnd(hit.textNode, hit.end);
      const rect = range.getBoundingClientRect();
      if (rect && (rect.height > 0 || rect.width > 0)) {
        const targetTop = window.scrollY + rect.top - (window.innerHeight - rect.height) / 2;
        window.scrollTo(window.scrollX, Math.max(0, targetTop));
        return;
      }
    } catch {
      // Fall through to anchor element scroll.
    }
    hit.node.scrollIntoView({ block: 'center', inline: 'nearest' });
  }

  function move(delta) {
    if (!hits.length) return;
    if (!useHighlights && current >= 0) hits[current].classList.remove('find-current');
    current = current < 0
      ? (delta > 0 ? 0 : hits.length - 1)
      : (current + delta + hits.length) % hits.length;
    const hit = hits[current];
    if (useHighlights) {
      const activeHighlight = new Highlight(hit.range);
      activeHighlight.priority = 1;
      CSS.highlights.set('reading-match-active', activeHighlight);
      scrollRangeIntoCenter(hit);
    } else {
      hit.classList.add('find-current');
      hit.scrollIntoView({ block: 'center', inline: 'nearest' });
    }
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
