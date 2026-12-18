import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

async function request(options, fallback) {
  const response = await fetch('/api/requests', { ...options, cache: 'no-store' });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.error || fallback);
  }
  return response.json();
}

function App() {
  const [subject, setSubject] = useState('');
  const [requests, setRequests] = useState([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [listError, setListError] = useState('');
  const [createError, setCreateError] = useState('');
  const [success, setSuccess] = useState('');

  async function load() {
    setLoading(true);
    setListError('');
    try {
      setRequests(await request({}, 'Список заявок временно недоступен.'));
    } catch (error) {
      setListError(error instanceof TypeError ? 'Список заявок временно недоступен. Повторите попытку.' : error.message);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { load(); }, []);

  async function submit(event) {
    event.preventDefault();
    setSaving(true);
    setCreateError('');
    setSuccess('');
    try {
      await request({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ subject: subject.trim() }),
      }, 'Не удалось подтвердить создание заявки. Обновите список перед повторной попыткой.');
      setSubject('');
      setSuccess('Заявка создана.');
      await load();
    } catch (error) {
      setCreateError(error instanceof TypeError ? 'Не удалось подтвердить создание заявки. Обновите список перед повторной попыткой.' : error.message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <main>
      <header><span>Учебный стенд</span><h1>Заявки</h1></header>
      <section>
        <h2>Новая заявка</h2>
        <form onSubmit={submit}>
          <label htmlFor="subject">Тема заявки</label>
          <input id="subject" value={subject} onChange={event => setSubject(event.target.value)} maxLength={500}
            placeholder="Например, настройка доступа" required disabled={saving} />
          <button type="submit" disabled={saving || loading || !subject.trim()}>{saving ? 'Создаём…' : 'Создать заявку'}</button>
        </form>
        {createError && <p role="alert" className="error">{createError}</p>}
        {success && <p role="status" className="success">{success}</p>}
      </section>
      <section>
        <div className="list-heading"><h2>Список заявок</h2>
          <button className="secondary" onClick={load} disabled={loading || saving}>{loading ? 'Загрузка…' : 'Обновить'}</button>
        </div>
        {listError && <p role="alert" className="error">{listError} {requests.length > 0 && 'Показаны данные последней успешной загрузки.'}</p>}
        {!requests.length && !loading && !listError && <p className="muted">Заявок пока нет.</p>}
        <ul>{requests.map(item => <li key={item.id}>
          <strong>{item.subject}</strong>
          <time dateTime={item.created_at}>{new Date(item.created_at).toLocaleString('ru-RU')}</time>
        </li>)}</ul>
      </section>
    </main>
  );
}

createRoot(document.getElementById('root')).render(<App />);
