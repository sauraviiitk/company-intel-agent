/**
 * Optional: start the pipeline seconds after someone edits the Sheet.
 * Setup: Sheet > Extensions > Apps Script, paste this, set APP_URL, then Triggers > Add trigger >
 * onSheetEdit, "From spreadsheet", "On edit". Edits made through the API don't fire it, so the
 * pipeline's own writes can't start a loop.
 */
const APP_URL = 'https://YOUR-APP.onrender.com';

function onSheetEdit(e) {
  const sheet = e.range.getSheet();
  const headers = sheet.getRange(1, 1, 1, sheet.getLastColumn()).getValues()[0];
  const inputs = headers.slice(e.range.getColumn() - 1, e.range.getLastColumn());
  if (!inputs.some(h => ['company', 'website'].includes(String(h).trim().toLowerCase()))) return;
  UrlFetchApp.fetch(APP_URL + '/api/run?trigger=sheet-edit', {
    method: 'post',
    muteHttpExceptions: true,
  });
}
