const EMOTION_LABELS = {neutral: 'Обычная', joy: 'Радость', anxiety: 'Тревога', anger: 'Раздражение', whisper: 'Шёпот'};
const form = document.querySelector('#casting-form');
const description = document.querySelector('#casting-description');
const speechText = document.querySelector('#casting-text');
const seedsInput = document.querySelector('#casting-seeds');
const similarityInput = document.querySelector('#casting-similarity');
const generateButton = document.querySelector('#generate-casting');
const status = document.querySelector('#casting-status');
const resultSection = document.querySelector('#casting-result-section');
const result = document.querySelector('#casting-result');
const sessionsContainer = document.querySelector('#casting-sessions');
const sessionsEmpty = document.querySelector('#casting-sessions-empty');

let sessions = [];
let currentSessionId = null;
let voices = [];
let generating = false;
const savedMarkUpdaters = new Set();

document.body.classList.toggle('light', localStorage.getItem('projectTheme') === 'light');

function setStatus(message, error = false) {
  status.textContent = message;
  status.classList.toggle('error', error);
}

function formatNumber(value, digits) {
  return Number(value).toFixed(digits).replace('.', ',');
}

function errorMessage(response, fallback) {
  return response.json().then(data => {
    if (data && typeof data.error === 'string' && data.error) return data.error;
    return fallback + ' (код ' + response.status + ').';
  }).catch(() => fallback + ' (код ' + response.status + ').');
}

function parseSeeds(raw) {
  const parts = raw.split(',').map(item => item.trim());
  if (!parts.length || parts.some(item => !/^\d+$/.test(item))) {
    throw new Error('Сиды указываются целыми числами через запятую.');
  }
  return parts.map(Number);
}

function voiceName(id) {
  const voice = voices.find(item => item.id === id);
  return voice ? voice.name : '';
}

function populateParentSelect(select) {
  const none = document.createElement('option');
  none.value = '';
  none.textContent = 'Создать отдельный голос';
  select.append(none);
  for (const voice of voices.filter(item => !item.parent_id)) {
    const option = document.createElement('option');
    option.value = voice.id;
    option.textContent = voice.name;
    select.append(option);
  }
}

function createCard(session, candidate) {
  const card = document.createElement('article');
  card.className = 'casting-card';

  const title = document.createElement('h3');
  title.textContent = candidate.name;
  card.append(title);

  const audio = document.createElement('audio');
  audio.controls = true;
  audio.preload = 'none';
  audio.src = candidate.audio_url;
  card.append(audio);

  const meta = document.createElement('div');
  meta.className = 'casting-meta';
  const labels = [
    ['Эмоция', EMOTION_LABELS[candidate.emotion] || candidate.emotion],
    ['Сид', String(candidate.seed)],
    ['Длительность', candidate.seconds == null ? '—' : formatNumber(candidate.seconds, 1) + ' с'],
    ['Похожесть', candidate.similarity == null ? '—' : formatNumber(candidate.similarity, 2)],
  ];
  for (const [label, value] of labels) {
    const item = document.createElement('span');
    item.textContent = label + ': ' + value;
    meta.append(item);
  }
  card.append(meta);

  const savedMark = document.createElement('p');
  savedMark.className = 'casting-saved';
  function updateSavedMark() {
    if (!candidate.saved_voice_id) {
      savedMark.hidden = true;
      savedMark.textContent = '';
      return;
    }
    const name = voiceName(candidate.saved_voice_id);
    savedMark.hidden = false;
    savedMark.textContent = 'Сохранён' + (name ? ': ' + name : '');
  }
  savedMarkUpdaters.add(updateSavedMark);
  updateSavedMark();
  card.append(savedMark);

  const actions = document.createElement('div');
  actions.className = 'casting-card-actions';
  const saveToggle = document.createElement('button');
  saveToggle.type = 'button';
  saveToggle.textContent = 'Сохранить в голос';
  const deleteButton = document.createElement('button');
  deleteButton.type = 'button';
  deleteButton.className = 'casting-danger';
  deleteButton.textContent = 'Удалить';
  actions.append(saveToggle, deleteButton);
  card.append(actions);

  const savePanel = document.createElement('div');
  savePanel.className = 'casting-save-panel';
  savePanel.hidden = true;

  const nameLabel = document.createElement('label');
  nameLabel.textContent = 'Название голоса';
  const nameInput = document.createElement('input');
  nameInput.type = 'text';
  nameInput.maxLength = 120;
  nameInput.value = candidate.name;
  nameInput.placeholder = 'Например, Баритон';
  nameLabel.append(nameInput);

  const parentLabel = document.createElement('label');
  parentLabel.textContent = 'Связать с голосом';
  const parentSelect = document.createElement('select');
  populateParentSelect(parentSelect);
  parentLabel.append(parentSelect);

  const transferLabel = document.createElement('label');
  transferLabel.className = 'casting-check';
  const transferInput = document.createElement('input');
  transferInput.type = 'checkbox';
  transferInput.checked = true;
  transferLabel.append(transferInput, document.createTextNode(' Перенести эмоцию в тембр голоса'));

  function updateTransferVisibility() {
    transferLabel.hidden = !(parentSelect.value && candidate.emotion !== 'neutral');
  }
  parentSelect.addEventListener('change', updateTransferVisibility);
  updateTransferVisibility();

  const saveButton = document.createElement('button');
  saveButton.type = 'button';
  saveButton.textContent = 'Сохранить';
  const saveStatus = document.createElement('span');
  saveStatus.className = 'casting-status';
  saveStatus.setAttribute('role', 'status');

  savePanel.append(nameLabel, parentLabel, transferLabel, saveButton, saveStatus);
  card.append(savePanel);

  saveToggle.addEventListener('click', () => {
    savePanel.hidden = !savePanel.hidden;
    if (!savePanel.hidden) nameInput.focus();
  });

  saveButton.addEventListener('click', async () => {
    const name = nameInput.value.trim();
    if (!name) {
      saveStatus.textContent = 'Укажите название голоса.';
      saveStatus.classList.add('error');
      return;
    }
    saveButton.disabled = true;
    saveStatus.classList.remove('error');
    saveStatus.textContent = 'Сохранение…';
    try {
      const response = await fetch('/api/casting/save', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          session: session.id,
          id: candidate.id,
          name,
          parent_id: parentSelect.value || null,
          transfer: transferInput.checked,
        }),
      });
      if (!response.ok) throw new Error(await errorMessage(response, 'Не удалось сохранить голос'));
      const saved = await response.json();
      if (saved && typeof saved.id === 'string') candidate.saved_voice_id = saved.id;
      await loadVoices();
      for (const update of savedMarkUpdaters) update();
      saveStatus.classList.remove('error');
      saveStatus.textContent = 'Голос «' + ((saved && saved.name) || name) + '» сохранён.';
      savePanel.hidden = true;
      saveToggle.textContent = 'Сохранить ещё';
    } catch (error) {
      saveStatus.textContent = error.message || 'Не удалось сохранить голос.';
      saveStatus.classList.add('error');
    } finally {
      saveButton.disabled = false;
    }
  });

  deleteButton.addEventListener('click', async () => {
    deleteButton.disabled = true;
    try {
      const response = await fetch('/api/casting/delete', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({session: session.id, id: candidate.id}),
      });
      if (!response.ok) throw new Error(await errorMessage(response, 'Не удалось удалить кандидата'));
      session.candidates = session.candidates.filter(item => item.id !== candidate.id);
      render();
    } catch (error) {
      deleteButton.disabled = false;
      setStatus(error.message || 'Не удалось удалить кандидата.', true);
    }
  });

  return card;
}

function createSessionItem(session, open) {
  const article = document.createElement('article');
  article.className = 'casting-session';

  const details = document.createElement('details');
  details.open = open;
  const summary = document.createElement('summary');
  const created = new Date(session.created);
  const date = Number.isNaN(created.getTime())
    ? session.created
    : created.toLocaleString('ru-RU', {day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit'});
  const shortDescription = session.description.length > 80 ? session.description.slice(0, 80) + '…' : session.description;
  summary.textContent = date + ' · ' + shortDescription + ' · кандидатов: ' + session.candidates.length;
  details.append(summary);

  const body = document.createElement('div');
  body.className = 'casting-session-body';
  const sessionText = document.createElement('p');
  sessionText.className = 'casting-session-text';
  sessionText.textContent = session.text;
  body.append(sessionText);
  if (session.candidates.length) {
    const cards = document.createElement('div');
    cards.className = 'casting-cards';
    for (const candidate of session.candidates) cards.append(createCard(session, candidate));
    body.append(cards);
  } else {
    const empty = document.createElement('p');
    empty.className = 'casting-hint';
    empty.textContent = 'Все кандидаты этой сессии удалены.';
    body.append(empty);
  }
  details.append(body);
  article.append(details);

  const removeButton = document.createElement('button');
  removeButton.type = 'button';
  removeButton.className = 'casting-danger casting-session-delete';
  removeButton.textContent = 'Удалить сессию';
  removeButton.addEventListener('click', async () => {
    removeButton.disabled = true;
    try {
      const response = await fetch('/api/casting/delete', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({session: session.id}),
      });
      if (!response.ok) throw new Error(await errorMessage(response, 'Не удалось удалить сессию'));
      sessions = sessions.filter(item => item.id !== session.id);
      if (currentSessionId === session.id) currentSessionId = null;
      render();
    } catch (error) {
      removeButton.disabled = false;
      setStatus(error.message || 'Не удалось удалить сессию.', true);
    }
  });
  article.append(removeButton);
  return article;
}

function render() {
  savedMarkUpdaters.clear();
  const current = sessions.find(item => item.id === currentSessionId);
  result.replaceChildren();
  if (current) {
    for (const candidate of current.candidates) result.append(createCard(current, candidate));
    resultSection.hidden = false;
  } else {
    resultSection.hidden = true;
  }
  sessionsContainer.replaceChildren();
  sessionsEmpty.hidden = sessions.length > 0;
  for (const session of sessions) sessionsContainer.append(createSessionItem(session, session.id === currentSessionId));
}

async function loadVoices() {
  try {
    const response = await fetch('/api/voices');
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (Array.isArray(data)) voices = data;
  } catch {
    // Without the list the save form still allows creating a separate voice.
  }
}

async function loadSessions() {
  try {
    const response = await fetch('/api/casting/sessions');
    if (!response.ok) throw new Error();
    const data = await response.json();
    sessions = Array.isArray(data.sessions) ? data.sessions : [];
  } catch {
    setStatus('Не удалось загрузить прошлые сессии.', true);
  }
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (generating) return;
  let payload;
  try {
    const emotions = [...form.querySelectorAll('input[name="emotion"]:checked')].map(input => input.value);
    if (!emotions.length) throw new Error('Выберите хотя бы одну эмоцию.');
    const seeds = parseSeeds(seedsInput.value);
    if (seeds.length < 1 || seeds.length > 4) throw new Error('Укажите от 1 до 4 сидов.');
    if (new Set(seeds).size !== seeds.length) throw new Error('Сиды не должны повторяться.');
    if (seeds.some(seed => seed > 2147483647)) throw new Error('Сиды должны быть от 0 до 2147483647.');
    if (emotions.length * seeds.length > 12) throw new Error('Слишком много кандидатов: не более 12.');
    const descriptionText = description.value.trim();
    const textValue = speechText.value.trim();
    if (descriptionText.length < 10 || descriptionText.length > 1000) {
      throw new Error('Описание должно содержать от 10 до 1000 символов.');
    }
    if (textValue.length < 1 || textValue.length > 300) throw new Error('Текст должен содержать от 1 до 300 символов.');
    payload = {description: descriptionText, text: textValue, emotions, seeds, similarity: similarityInput.checked};
  } catch (error) {
    setStatus(error.message, true);
    return;
  }
  generating = true;
  generateButton.disabled = true;
  setStatus('Генерация… это может занять несколько минут');
  try {
    const response = await fetch('/api/casting/generate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    if (!response.ok) throw new Error(await errorMessage(response, 'Не удалось подобрать голоса'));
    const session = await response.json();
    sessions = [session, ...sessions.filter(item => item.id !== session.id)];
    currentSessionId = session.id;
    render();
    setStatus('Готово: кандидатов — ' + session.candidates.length + '.');
  } catch (error) {
    setStatus(error.message || 'Не удалось подобрать голоса.', true);
  } finally {
    generating = false;
    generateButton.disabled = false;
  }
});

async function init() {
  await Promise.all([loadVoices(), loadSessions()]);
  render();
}
init();
