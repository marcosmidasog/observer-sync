/**
 * Observer API: a tiny JSON API over the "Observer data" Google Sheet.
 * Used by the Garmin sync (GitHub Actions) and the Lovable app.
 *
 * Deploy: Deploy > New deployment > Web app, Execute as: Me, Who has access: Anyone.
 * Every request must send the secret key stored in cell B1 of the "Config" tab.
 *
 * POST body (JSON): { "key": "...", "action": "...", ...params }
 *   getMetrics                         -> active metrics sorted by Order
 *   getDay        { date }             -> Daily Log row for YYYY-MM-DD or null
 *   getHistory    { days | since }     -> Daily Log rows, Date ascending
 *   saveDay       { date, fields }     -> upsert one day, only the given fields
 *   saveDays      { rows: [{date, fields}] } -> upsert many days in one call
 *   getLatestReview                    -> newest Reviews row or null
 *   addReview     { review }           -> append a Reviews row
 * Unknown field names become new columns, so adding a metric only needs a Metrics row.
 */
var SPREADSHEET_ID = '1FnWMBUaBOXtIo2z56hAdFUMGJM-QWUgYxQW73Q97VL4';
var TZ = 'Europe/Madrid';
var TEXT_COLS = { 'Date': 1, 'Checked in at': 1, 'Synced at': 1, 'Started': 1, 'Period start': 1, 'Period end': 1 };

function doPost(e) {
  var out;
  try {
    var body = JSON.parse((e && e.postData && e.postData.contents) || '{}');
    var key = String(sheet_('Config').getRange('B1').getValue() || '');
    if (key.length < 16 || body.key !== key) throw new Error('unauthorized');
    out = { ok: true, data: route_(body) };
  } catch (err) {
    out = { ok: false, error: String(err && err.message || err) };
  }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}

function doGet() {
  return ContentService.createTextOutput(JSON.stringify({ ok: true, service: 'observer' }))
    .setMimeType(ContentService.MimeType.JSON);
}

function route_(b) {
  switch (b.action) {
    case 'getMetrics': return getMetrics_();
    case 'getDay': return getDay_(b.date);
    case 'getHistory': return getHistory_(b.days, b.since);
    case 'saveDay': return withLock_(function () { return saveDays_([{ date: b.date, fields: b.fields }])[0]; });
    case 'saveDays': return withLock_(function () { return saveDays_(b.rows || []); });
    case 'getLatestReview': return getLatestReview_();
    case 'addReview': return withLock_(function () { return addReview_(b.review || {}); });
    default: throw new Error('unknown action: ' + b.action);
  }
}

function withLock_(fn) {
  var lock = LockService.getScriptLock();
  lock.waitLock(20000);
  try { return fn(); } finally { lock.releaseLock(); }
}

function sheet_(name) {
  var sh = SpreadsheetApp.openById(SPREADSHEET_ID).getSheetByName(name);
  if (!sh) throw new Error('missing tab ' + name);
  return sh;
}

function cell_(header, v) {
  if (v === '' || v === null || v === undefined) return null;
  if (v instanceof Date) {
    return Utilities.formatDate(v, TZ, header === 'Date' || header === 'Started' || header.indexOf('Period') === 0
      ? 'yyyy-MM-dd' : "yyyy-MM-dd'T'HH:mm:ssXXX");
  }
  if (header === 'Tags') return String(v).split(',').map(function (s) { return s.trim(); }).filter(String);
  return v;
}

function readTable_(name) {
  var sh = sheet_(name);
  var values = sh.getDataRange().getValues();
  var headers = values.shift().map(String);
  var rows = values.filter(function (r) { return r.join('') !== ''; }).map(function (r) {
    var o = {};
    headers.forEach(function (h, i) { if (h) o[h] = cell_(h, r[i]); });
    return o;
  });
  return { sheet: sh, headers: headers, rows: rows };
}

function getMetrics_() {
  return readTable_('Metrics').rows
    .filter(function (m) { return m.Active === true || String(m.Active).toUpperCase() === 'TRUE'; })
    .sort(function (a, b) { return (a.Order || 0) - (b.Order || 0); });
}

function getDay_(date) {
  var rows = readTable_('Daily Log').rows;
  for (var i = 0; i < rows.length; i++) if (rows[i].Date === date) return rows[i];
  return null;
}

function getHistory_(days, since) {
  if (!since) {
    var d = new Date();
    d.setDate(d.getDate() - Math.min(Number(days) || 30, 3650));
    since = Utilities.formatDate(d, TZ, 'yyyy-MM-dd');
  }
  return readTable_('Daily Log').rows
    .filter(function (r) { return r.Date && r.Date >= since; })
    .sort(function (a, b) { return a.Date < b.Date ? -1 : 1; });
}

function toCell_(header, v) {
  if (v === null || v === undefined) return '';
  if (header === 'Tags' && Array.isArray(v)) return v.join(', ');
  if (typeof v === 'object') return JSON.stringify(v);
  return v;
}

function saveDays_(items) {
  var sh = sheet_('Daily Log');
  var lastCol = sh.getLastColumn();
  var headers = sh.getRange(1, 1, 1, lastCol).getValues()[0].map(String);
  // add any new columns first
  items.forEach(function (it) {
    Object.keys(it.fields || {}).forEach(function (k) {
      if (headers.indexOf(k) === -1) {
        headers.push(k);
        if (sh.getMaxColumns() < headers.length) sh.insertColumnsAfter(sh.getMaxColumns(), 5);
        sh.getRange(1, headers.length).setValue(k).setFontWeight('bold');
      }
    });
  });
  var dateCol = headers.indexOf('Date') + 1;
  var n = Math.max(sh.getLastRow() - 1, 0);
  var dates = n ? sh.getRange(2, dateCol, n, 1).getValues().map(function (r) { return cell_('Date', r[0]); }) : [];
  var results = [];
  items.forEach(function (it) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(it.date || '')) throw new Error('bad date ' + it.date);
    var idx = dates.indexOf(it.date);
    var row;
    if (idx === -1) {
      row = sh.getLastRow() + 1;
      sh.getRange(row, dateCol).setNumberFormat('@').setValue(it.date);
      dates.push(it.date);
    } else {
      row = idx + 2;
    }
    Object.keys(it.fields || {}).forEach(function (k) {
      var c = sh.getRange(row, headers.indexOf(k) + 1);
      if (TEXT_COLS[k]) c.setNumberFormat('@');
      c.setValue(toCell_(k, it.fields[k]));
    });
    results.push({ date: it.date, row: row, created: idx === -1 });
  });
  return results;
}

function getLatestReview_() {
  var rows = readTable_('Reviews').rows;
  if (!rows.length) return null;
  rows.sort(function (a, b) { return String(a['Period end'] || '') < String(b['Period end'] || '') ? -1 : 1; });
  return rows[rows.length - 1];
}

function addReview_(review) {
  var t = readTable_('Reviews');
  var row = t.headers.map(function (h) { return toCell_(h, review[h]); });
  var r = t.sheet.getLastRow() + 1;
  t.sheet.getRange(r, 1, 1, row.length).setNumberFormat('@').setValues([row]);
  return { row: r };
}

/** Run once from the editor to give Google permission (it shows the permission screen). */
function authorize() {
  Logger.log(readTable_('Metrics').rows.length + ' metrics, ' + readTable_('Daily Log').rows.length + ' days');
}
