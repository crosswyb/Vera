'use strict';

window.createAskModelPicker = ({root, trigger, api, onChange}) => {
  const names = {default:'默认', none:'关闭', minimal:'极低', low:'低', medium:'中', high:'高', xhigh:'很高', max:'最高'};
  let catalog = {profiles:[], default_id:null};
  let selectedId = null;
  let effort = '';
  let stale = false;
  let loading = false;
  let error = '';
  let sequence = 0;
  const selected = () => catalog.profiles.find(profile => profile.id === selectedId);
  const node = (tag, label, className) => {
    const element = root.ownerDocument.createElement(tag);
    if (label) element.textContent = label;
    if (className) element.className = className;
    return element;
  };

  function close(restoreFocus = false) {
    root.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    if (restoreFocus) trigger.focus();
  }
  function selection() {
    const profile = selected();
    if (stale || loading || error || !profile) return {};
    return {model_profile_id:profile.id, model_profile_version:profile.version,
      ...(effort ? {reasoning_effort:effort} : {})};
  }
  function render() {
    const profile = selected();
    trigger.textContent = stale ? '重新选择模型' : profile
      ? [profile.name, effort && (names[effort] || effort)].filter(Boolean).join(' · ') : '选择模型';
    trigger.title = trigger.textContent;
    const children = [];
    if (loading || error || stale || !catalog.profiles.length) {
      const info = node('p', loading ? '正在读取模型…' : error || (stale ? '模型设置已更新，请重新选择。' : '暂无可用的文字模型。'), 'setting-note');
      info.setAttribute('role', 'status');
      children.push(info);
      if (error) {
        const button = node('button', '重新读取', 'text-button');
        button.type = 'button';
        button.addEventListener('click', refresh);
        children.push(button);
      }
    }
    if (!loading && !error && catalog.profiles.length) {
      const list = node('div', '', 'ask-model-list');
      list.setAttribute('aria-label', '文字模型');
      list.setAttribute('role', 'group');
      for (const model of catalog.profiles) {
        const button = node('button', '', 'ask-model-choice');
        button.type = 'button';
        button.setAttribute('aria-pressed', String(!stale && model.id === selectedId));
        const label = node('span', '', 'ask-model-label');
        const [name, ...rest] = String(model.name || '').split(' · ');
        label.append(node('span', name, 'ask-model-name'));
        if (rest.length) label.append(node('span', rest.join(' · '), 'ask-model-provider'));
        const check = node('span', '', 'ask-model-check');
        check.setAttribute('aria-hidden', 'true');
        button.append(label, check);
        button.addEventListener('click', () => {
          const hadEfforts = Boolean(model.efforts.length);
          if (stale || selectedId !== model.id) effort = '';
          selectedId = model.id;
          stale = false;
          render();
          if (!hadEfforts) close(true);
          else listFocus(model.id);
          onChange?.();
        });
        button.dataset.profile = model.id;
        list.append(button);
      }
      children.push(list);
      if (!stale && profile) {
        const controls = node('div', '', 'ask-effort-control');
        if (profile.efforts.length) {
          const levels = ['', ...profile.efforts];
          const label = node('label', '推理强度');
          label.htmlFor = 'ask-reasoning-effort';
          const slider = node('input');
          slider.type = 'range';
          slider.id = label.htmlFor;
          slider.min = '0';
          slider.max = String(levels.length - 1);
          slider.step = '1';
          slider.value = String(Math.max(0, levels.indexOf(effort)));
          const value = node('output');
          value.htmlFor = slider.id;
          const update = () => {
            value.textContent = effort ? names[effort] || effort : `沿用设置 · ${names[profile.default_effort] || profile.default_effort}`;
            slider.setAttribute('aria-valuetext', value.textContent);
          };
          update();
          slider.addEventListener('input', () => {
            effort = levels[Number(slider.value)];
            update();
            trigger.textContent = [profile.name, effort && (names[effort] || effort)].filter(Boolean).join(' · ');
            trigger.title = trigger.textContent;
            onChange?.();
          });
          controls.append(label, value, slider);
        } else {
          controls.append(node('p', '推理强度沿用设置', 'setting-note'));
        }
        children.push(controls);
      }
    }
    root.replaceChildren(...children);
  }
  function listFocus(id) {
    const buttons = [...root.querySelectorAll('.ask-model-choice')];
    (buttons.find(button => button.dataset.profile === id) || buttons[0])?.focus();
  }
  async function refresh() {
    const request = ++sequence;
    loading = true;
    error = '';
    render();
    onChange?.();
    try {
      const data = await api('/live/v2/ask/models');
      if (sequence !== request) return false;
      const previous = selected();
      catalog = data;
      if (previous && previous.version !== selected()?.version) stale = true;
      else if (!selectedId && !stale) selectedId = catalog.default_id;
      return true;
    } catch (failure) {
      if (sequence === request) error = failure.message || '未能读取模型设置。';
      return false;
    } finally {
      if (sequence === request) {
        loading = false;
        render();
        if (!root.hidden && root.contains(root.ownerDocument.activeElement) === false &&
            root.ownerDocument.activeElement === trigger) listFocus(selectedId);
        onChange?.();
      }
    }
  }
  function reset() {
    ++sequence;
    catalog = {profiles:[], default_id:null};
    selectedId = null;
    effort = '';
    error = '';
    stale = loading = false;
    close();
    render();
  }
  trigger.setAttribute('aria-haspopup', 'dialog');
  root.setAttribute('role', 'dialog');
  root.setAttribute('aria-label', '模型与推理强度');
  trigger.addEventListener('click', () => {
    if (!root.hidden) { close(); return; }
    root.hidden = false;
    trigger.setAttribute('aria-expanded', 'true');
    if (!loading && (!catalog.profiles.length || error)) void refresh();
    else listFocus(selectedId);
  });
  root.ownerDocument.addEventListener('pointerdown', event => {
    if (!root.hidden && !root.contains(event.target) && !trigger.contains(event.target)) close();
  });
  root.ownerDocument.addEventListener('keydown', event => {
    if (!root.hidden && event.key === 'Escape' && !root.ownerDocument.querySelector('dialog[open]')) {
      event.preventDefault();
      close(true);
    }
  });
  return {refresh, reset, close, selection, ready:() => Boolean(selection().model_profile_id)};
};
