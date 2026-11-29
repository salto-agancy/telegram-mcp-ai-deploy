let selection;

export function renderMenu(data, {show, button, api, back, heading, messages}) {
  function open(id, name) {
    selection = {name, chats: new Map(), changes: {}};
    return api('browse', id);
  }
  if (data.step === 'access') {
    selection = null;
    heading('Доступ к чатам');
    if (data.notice && !data.retry_after) show('p', data.notice);
    show('p','Сообщения проходят через сервер владельца и выбранный вами ИИ-сервис. Переписки не сохраняются. Подключение на ваш риск. Отключить можно в любой момент');
    show('p', 'Администратор сервера может получить доступ к данным.');
    show('p', 'Закрытый чат: t.me/c/…');
    const link = show('input', '', {type:'text', placeholder:'Ссылка t.me/… или @имя', ariaLabel:'Ссылка на чат'});
    button('Добавить чат', () => api('link_add', link.value.trim())).className = 'primary';
    for (const chat of data.chats ?? []) {
      const row = show('p', chat.name + ' ');
      show('span', '✓ Подключён ', {className:'connected-label'}, row);
      show('button', 'Убрать ручной доступ', {onclick:()=>api('peer_remove', chat.id)}, row);
    }
    if (data.more_manual) button('Все добавленные вручную', () => open('manual', 'Добавленные вручную'));
    button('Все чаты', () => open('all', 'Все чаты'));
    show('p', 'Папки Telegram');
    show('p', 'Можно выбрать отдельные чаты или автоматически подключить всю папку.');
    for (const folder of data.folders ?? []) {
      const row = show('section', '');
      show('button', folder.name + ' ›', {onclick:()=>open(folder.id, folder.name)}, row);
      show('button', folder.enabled ? '✓ Подключено автоматически' : 'Подключить всю папку',
        {className:folder.enabled ? 'folder-on' : '', ariaPressed:String(folder.enabled),
         ariaLabel:(folder.enabled ? 'Отключить папку ' : 'Подключить папку ') + folder.name,
         onclick:()=>api(folder.enabled ? 'folder_remove' : 'folder_add', folder.id)}, row);
    }
    button('Обновить список', () => api('folders'));
    button('Назад', back);

    return;
  }
  if (data.step === 'browse_saved') {
    for (const [id, enabled] of Object.entries(data.changes)) {
      selection.chats.get(id).enabled = enabled;
    }
    selection.changes = {};
    messages.textContent = '✓ Доступ обновлён.';
  } else {
    selection.page = data.page;
    selection.more = data.more;
    for (const chat of data.chats) selection.chats.set(chat.id, chat);
  }
  heading(selection.name);
  show('p', 'Снятая галочка закрывает доступ и через другие папки.');
  if (!selection.chats.size) {
    show('p', selection.more ? 'На этой странице чатов нет. Можно загрузить ещё.' : 'Чатов нет.');
  }
  for (const chat of selection.chats.values()) {
    const row = show('label', '');
    const input = show('input', '', {type:'checkbox', checked:selection.changes[chat.id] ?? chat.enabled}, row);
    show('span', chat.name, {}, row);
    input.onchange = () => {
      if (chat.enabled === input.checked) delete selection.changes[chat.id];
      else if (Object.keys(selection.changes).length < 100 || chat.id in selection.changes) {
        selection.changes[chat.id] = input.checked;
      } else {
        input.checked = chat.enabled;
        messages.textContent = 'Сохраните текущий выбор, чтобы продолжить.';
      }
      save.disabled = !Object.keys(selection.changes).length;
    };
  }
  if (selection.more) button('Загрузить ещё', () => api('browse_more', {page:selection.page}));
  const save = button('Сохранить доступ', () => api('browse_set', {page:selection.page, changes:selection.changes}));
  save.disabled = !Object.keys(selection.changes).length;
  save.className = 'primary';
  button('Назад', back);
}

export function canLeave() {
  return !Object.keys(selection?.changes ?? {}).length || confirm('Выйти без сохранения изменений?');
}
