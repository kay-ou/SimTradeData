import { useEffect, useState } from 'react';
import { api } from './api';
import { t, translateError } from './i18n';

const emptyCredentials = () => ({ hithink: { api_key: '' }, longbridge: { app_key: '', app_secret: '', access_token: '' } });

export default function Settings({ active }) {
  const [settings, setSettings] = useState(null);
  const [dataDir, setDataDir] = useState('');
  const [credentials, setCredentials] = useState(emptyCredentials);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    api('/api/settings', undefined, controller.signal).then(value => {
      setSettings(value); setDataDir(value.data_dir);
    }).catch(reason => { if (reason.name !== 'AbortError') setError(reason.message); });
    return () => controller.abort();
  }, []);
  async function save(event) {
    event.preventDefault(); setPending(true); setError(''); setMessage('');
    try {
      const value = await api('/api/settings', { data_dir: dataDir, sources: credentials });
      setSettings(value); setCredentials(emptyCredentials());
      setMessage(t(value.restart_required ? '设置已保存。请重启管理台以使用所选数据目录；命令行 --data-dir 优先。' : '设置已保存，凭据输入框已清空。'));
    } catch (reason) { setError(reason.message); }
    finally { setPending(false); }
  }
  function credential(source, field, label) {
    return <label key={field}>{label}<input type="password" autoComplete="off" value={credentials[source][field]}
      placeholder={t(settings?.sources[source]?.[field] ? '已配置，留空保留' : '尚未配置')}
      onChange={event => setCredentials(previous => ({ ...previous, [source]: { ...previous[source], [field]: event.target.value } }))} /></label>;
  }
  return <details className="source-settings"><summary>{t('设置：数据目录与 API 凭据')}</summary>
    <form onSubmit={save}>
      <label>{t('中央数据目录')}<input type="text" value={dataDir} required onChange={event => setDataDir(event.target.value)} /></label>
      {settings && <p className="field-help">{t('当前使用：')}{settings.active_data_dir}</p>}
      <p className="field-help">{t('选择已有 cn.duckdb / us.duckdb / de.duckdb / tw.duckdb / hk.duckdb 所在目录。WSL 数据请在 WSL 中启动管理台，或填写服务可访问的共享路径。')}</p>
      <fieldset><legend>{t('同花顺金融数据')}</legend>
        <a href="https://fuyao.aicubes.cn/admin/" target="_blank" rel="noreferrer">{t('获取 API Key')}</a>
        {credential('hithink', 'api_key', 'API Key')}
      </fieldset>
      <fieldset><legend>Longbridge</legend>
        <a href="https://open.longbridge.com/dashboard" target="_blank" rel="noreferrer">{t('获取应用凭据')}</a>
        {credential('longbridge', 'app_key', 'App Key')}
        {credential('longbridge', 'app_secret', 'App Secret')}
        {credential('longbridge', 'access_token', 'Access Token')}
      </fieldset>
      <p className="field-help">{t('凭据仅保存在本机用户配置中，不写入项目目录；已保存的值不会返回页面。')}</p>
      <button type="submit" disabled={!settings || active || pending}>{t(pending ? '正在保存…' : '保存设置')}</button>
      {message && <p role="status">{message}</p>}
      {error && <p className="notice error" role="alert">{translateError(error)}</p>}
    </form>
  </details>;
}
