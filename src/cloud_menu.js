let selection;

const modes = {
  read: 'Только чтение',
  draft: 'Черновики',
  confirm: 'Отправка с подтверждением',
  schedule: 'По расписанию с подтверждением',
  direct: 'Отправка сразу',
};

const styles = `
.access-group {margin:22px 0}
.access-group h2 {font-size:13px;letter-spacing:.02em;color:var(--tg-theme-hint-color,#8b8b95);margin:0 0 8px}
.menu-row {display:flex;align-items:center;gap:12px;text-align:left}
button.menu-row {margin:0;border-radius:0;background:transparent;color:var(--text);padding-inline:0}
.menu-row+.menu-row,.chat-row+.chat-row,.app-row+.app-row {border-top:1px solid var(--bg)}
.menu-row .row-copy {flex:1;min-width:0;overflow-wrap:anywhere}
.sub {display:block;font-size:13px;font-weight:400;color:var(--tg-theme-hint-color,#8b8b95);margin-top:3px;overflow-wrap:anywhere}
.on {color:var(--tg-theme-link-color,var(--blue))}
.chevron {font-size:24px;font-weight:400;color:var(--tg-theme-hint-color,#8b8b95)}
.chat-row,.app-row {padding:10px 0}
.chat-row label {display:flex;align-items:center;gap:10px;padding:0}
.chat-row label>span {flex:1;overflow-wrap:anywhere}
.chat-row input {width:19px;height:19px;accent-color:var(--blue);flex:none}
.chat-row details,.quiet {font-size:14px}
.chat-row details {margin-left:29px}
.chat-row select {max-width:100%;font:inherit;border:1px solid var(--bg);border-radius:8px;padding:8px;margin:7px 0;background:var(--surface);color:var(--text)}
details summary {cursor:pointer}
button[hidden] {display:none}
`;

function style() {
  if (!document.head || document.getElementById('menu-style')) return;
  const el = document.createElement('style');
  el.id = 'menu-style';
  el.textContent = styles;
  document.head.append(el);
}

function group(show, title) {
  const section = show('section', '', {className:'access-group'});
  show('h2', title, {}, section);
  return section;
}

function row(show, group, title, subtitle, onclick, active=false) {
  const button = show('button', '', {className:'menu-row', onclick}, group);
  const copy = show('span', '', {className:'row-copy'}, button);
  show('span', title, {}, copy);
  if (subtitle) show('span', subtitle, {className:active ? 'sub on' : 'sub'}, copy);
  show('span', '›', {className:'chevron', ariaHidden:'true'}, button);
  return button;
}

export function renderHome(data, {show, button, api, heading, copy, example, closed}) {
  style();
  const linked = data.step === 'connected';
  heading('Telegram подключён');
  button('Настроить доступ', () => api('access')).className = 'primary';
  button('Проверить подключение', () => api('check'));

  const apps = group(show, 'Подключённые приложения');
  const connections = (data.connections ?? []).filter(item => item.domain);
  if (!connections.length) show('p', 'Подключений пока нет.', {className:'quiet'}, apps);
  for (const connection of connections) {
    const card = show('div', '', {className:'app-row'}, apps);
    show('strong', '✓ ' + connection.name, {}, card);
    show('span', connection.domain + (connection.write ? ' · действия разрешены' : ' · только чтение'),
      {className:'sub'}, card);
    const controls = show('details', '', {className:'quiet'}, card);
    show('summary', 'Права приложения', {}, controls);
    if (connection.write) {
      show('button', 'Оставить только чтение', {onclick:() => api('write_access', {id:connection.id, enabled:false})}, controls);
    } else {
      show('p', 'Приложение сможет действовать по правилам, которые ты задашь для каждого чата.', {}, controls);
      show('button', 'Разрешить действия', {onclick:() => api('write_access', {id:connection.id, enabled:true})}, controls);
    }
    show('button', 'Отключить приложение', {onclick:() => api('detach', connection.id)}, controls);
  }
  if (connections.some(item => item.write)) button('Черновики и подтверждения', () => api('deliveries'));

  const connector = show('details', '');
  show('summary', 'Подключить приложение', {}, connector);
  const address = show('code', data.mcp_url, {}, connector);
  show('button', 'Скопировать адрес MCP', {onclick:() => copy(data.mcp_url, address)}, connector);
  if (linked) example();

  if (linked) {
    const keys = show('details', '', {className:'quiet'});
    show('summary', 'Доступ для скриптов', {}, keys);
    show('p', 'Ключ нужен собственному скрипту. Perplexity, Claude и другие приложения с входом через Telegram подключаются отдельно.', {}, keys);
    for (const item of data.connections ?? []) {
      if (!item.domain) show('button', 'Отозвать ключ для скрипта', {onclick:() => api('detach', item.id)}, keys);
    }
    show('button', 'Создать ключ для скрипта', {onclick:() => api('api_key')}, keys);
    if (data.key_sent) show('p', 'Ключ отправлен в личный чат с ботом.', {}, keys);
  }
  closed();
  button('Удалить всё', () => { if (confirm('Отключить Telegram и освободить место?')) api('delete'); });
}

export function renderMenu(data, {show, button, api, back, heading, messages, copy}) {
  style();
  function open(id, name) {
    selection = {name, chats:new Map(), changes:{}};
    return api('browse', id);
  }

  if (data.step === 'access') {
    selection = null;
    heading('Доступ к чатам');
    if (data.notice && !data.retry_after) show('p', data.notice, {className:'quiet'});
    const folders = group(show, 'Папки Telegram');
    for (const folder of data.folders ?? []) {
      if (folder.unavailable) {
        row(show, folders, folder.name, 'Отключить автодоступ', () => api('folder_remove', folder.id));
      } else {
        row(show, folders, folder.name, folder.enabled ? 'Автодоступ включён' : 'Автодоступ выключен',
          () => open(folder.id, folder.name), folder.enabled);
      }
    }
    if (!data.folders?.length) show('p', 'Папок нет.', {className:'quiet'}, folders);

    const chats = group(show, 'Отдельные чаты');
    row(show, chats, 'Все чаты', 'Выбрать из списка', () => open('all', 'Все чаты'));
    if (data.chats?.length) {
      row(show, chats, 'Добавленные вручную', 'Настроить доступ к этим чатам', () => open('manual', 'Добавленные вручную'));
    }
    const link = show('details', '', {className:'quiet'}, chats);
    show('summary', 'Добавить по ссылке', {}, link);
    const input = show('input', '', {type:'text', placeholder:'Ссылка t.me/… или @имя', ariaLabel:'Ссылка на чат'}, link);
    show('button', 'Добавить чат', {className:'primary', onclick:() => api('link_add', input.value.trim())}, link);

    const consent = show('details', '', {className:'quiet'});
    show('summary', 'Как используется доступ', {}, consent);
    show('p', 'Сообщения проходят через сервер владельца и выбранный вами ИИ-сервис. Переписки не сохраняются. Подключение на ваш риск. Отключить можно в любой момент', {}, consent);
    show('p', 'Администратор сервера может получить доступ к данным.', {}, consent);
    button('Обновить список', () => api('folders'));
    return;
  }
  if (data.step === 'deliveries') {
    heading('Черновики и подтверждения');
    if (!data.items?.length) show('p', 'Новых запросов нет.');
    for (const item of data.items ?? []) {
      const card = show('section', '', {className:'app-row'});
      show('strong', item.chat, {}, card);
      show('span', item.app + ' · ' + modes[item.mode], {className:'sub'}, card);
      if (item.scheduled) show('p', new Date(item.scheduled).toLocaleString(), {}, card);
      const content = show('p', item.text, {}, card);
      if (item.mode === 'draft') {
        show('button', 'Скопировать черновик', {onclick:() => copy(item.text, content)}, card);
      } else {
        const label = item.scheduled ? 'Подтвердить расписание' : 'Отправить сообщение';
        show('button', label, {className:'primary', onclick:() => api('approve_delivery', item.id)}, card);
      }
      show('button', 'Убрать', {onclick:() => api('reject_delivery', item.id)}, card);
    }
    if (data.delivered) messages.textContent = '✓ ' + (data.delivered === 'schedule' ? 'Поставлено в расписание.' : 'Отправлено.');
    return;
  }
  if (data.step === 'browse_saved') {
    for (const [id, enabled] of Object.entries(data.changes)) {
      const chat = selection.chats.get(id);
      Object.assign(chat, {enabled, manual:enabled, excluded:!enabled});
      if (!enabled) chat.mode = 'read';
    }
    selection.changes = {};
    messages.textContent = '✓ Доступ обновлён.';
  } else if (data.step === 'mode_saved') {
    selection.chats.get(data.id).mode = data.mode;
    messages.textContent = '✓ Право изменено.';
  } else {
    selection.page = data.page;
    selection.more = data.more;
    selection.folder = data.folder;
    for (const chat of data.chats) selection.chats.set(chat.id, chat);
  }
  heading(selection.name);
  if (selection.folder) {
    const folder = selection.folder;
    const settings = group(show, 'Папка Telegram');
    show('span', folder.enabled ? '✓ Автодоступ включён' : 'Автодоступ выключен',
      {className:folder.enabled ? 'on' : ''}, settings);
    show('p', 'Автодоступ даёт право читать текущие и будущие чаты папки, кроме исключённых.', {className:'quiet'}, settings);
    show('button', folder.enabled ? 'Выключить автодоступ' : 'Включить автодоступ', {
      onclick:() => {
        if (canLeave() && (folder.enabled || confirm('Разрешить чтение текущих и будущих чатов папки?'))) {
          return api(folder.enabled ? 'folder_remove' : 'folder_add', folder.id);
        }
      }
    }, settings);
  }
  const chats = group(show, selection.folder ? 'Чаты в этой папке' : 'Чаты Telegram');
  if (!selection.chats.size) {
    show('p', selection.more ? 'Совпадений пока нет. Можно продолжить поиск.' : 'Доступных чатов здесь нет.', {className:'quiet'}, chats);
  }
  for (const chat of selection.chats.values()) {
    const card = show('div', '', {className:'chat-row'}, chats);
    const label = show('label', '', {}, card);
    const input = show('input', '', {type:'checkbox', checked:selection.changes[chat.id] ?? chat.enabled}, label);
    const text = show('span', chat.name, {}, label);
    const via = (chat.via ?? []).join(', ');
    const current = chat.excluded ? 'Исключён из всех папок' :
      [chat.manual ? 'Выбран отдельно' : '', via ? 'Через папку: ' + via : '',
       chat.enabled ? modes[chat.mode ?? 'read'] : 'Доступ закрыт'].filter(Boolean).join(' · ');
    const status = show('small', current, {className:'sub'}, text);
    input.onchange = () => {
      if (chat.enabled === input.checked) delete selection.changes[chat.id];
      else if (Object.keys(selection.changes).length < 100 || chat.id in selection.changes) {
        selection.changes[chat.id] = input.checked;
      } else {
        input.checked = chat.enabled;
        messages.textContent = 'Сохрани текущий выбор, чтобы продолжить.';
      }
      save.hidden = !Object.keys(selection.changes).length;
      status.textContent = chat.id in selection.changes ? (input.checked ? 'Будет доступен' : 'Будет исключён из всех папок') : current;
    };
    if (chat.enabled) {
      const permissions = show('details', '', {}, card);
      show('summary', 'Право отправки', {}, permissions);
      const select = show('select', '', {ariaLabel:'Право отправки для ' + chat.name}, permissions);
      for (const [value, text] of Object.entries(modes)) show('option', text, {value}, select);
      select.value = chat.mode ?? 'read';
      select.onchange = () => {
        const mode = select.value;
        select.value = chat.mode ?? 'read';
        if (!Object.keys(selection.changes).length &&
            (mode !== 'direct' || confirm('Разрешить приложениям с правом действий отправлять в этот чат сразу?'))) {
          return api('chat_mode', {page:selection.page, id:chat.id, mode});
        }
        if (Object.keys(selection.changes).length) messages.textContent = 'Сначала сохрани выбор чатов.';
      };
    }
  }
  if (selection.more) button('Загрузить ещё', () => api('browse_more', {page:selection.page}));
  const save = button('Сохранить доступ', () => api('browse_set', {page:selection.page, changes:selection.changes}));
  save.hidden = !Object.keys(selection.changes).length;
  save.className = 'primary';
  button('Назад', back);
}

export function canLeave() {
  return !Object.keys(selection?.changes ?? {}).length || confirm('Выйти без сохранения изменений?');
}
