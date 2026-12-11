/**
 * Google Apps Script: start the tw-disposal GitHub update on weekday evenings (Taipei time).
 *
 * Why not GitHub's own schedule: it often ran many hours late.
 * Why not an Apps Script "daily at 19:00" trigger: it fires any time in 19:00-19:59.
 * So a trigger runs this every 10 minutes and it starts the update inside two time windows:
 *   19:25-19:44  main run
 *   20:15-20:34  retry (data late, or the first run failed to start)
 * Each window starts at most one run per day.
 *
 * Setup (once):
 *   1. Project Settings > Script Properties: add GH_TOKEN = a GitHub fine-grained token
 *      for repo kasl05231/tw-disposal only, permission "Actions: Read and write".
 *   2. Run setup() once and allow the permissions it asks for.
 *   3. Run test() once: it starts one update now and logs GitHub's reply (204 = OK).
 */

const REPO = 'kasl05231/tw-disposal';
const WORKFLOW = 'update.yml';
const TZ = 'Asia/Taipei';
const WINDOWS = [['main', 1925, 1944], ['retry', 2015, 2034]];  // HHMM, Taipei

function setup() {
  // remove old triggers of this script, then run tick() every 10 minutes
  ScriptApp.getProjectTriggers().forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('tick').timeBased().everyMinutes(10).create();
  Logger.log('Trigger set: tick() every 10 minutes');
}

function tick() {
  const now = new Date();
  const day = Utilities.formatDate(now, TZ, 'u');          // 1 = Monday ... 7 = Sunday
  const hhmm = Number(Utilities.formatDate(now, TZ, 'HHmm'));
  const date = Utilities.formatDate(now, TZ, 'yyyyMMdd');
  if (day > 5) return;                                      // weekdays only
  const props = PropertiesService.getScriptProperties();
  for (const [name, from, to] of WINDOWS) {
    if (hhmm < from || hhmm > to) continue;
    const key = 'done_' + name;
    if (props.getProperty(key) === date) return;            // already started in this window today
    const code = dispatch();
    Logger.log(`${date} ${hhmm} ${name}: GitHub replied ${code}`);
    if (code === 204) props.setProperty(key, date);         // try again next tick if it failed
  }
}

function dispatch() {
  const token = PropertiesService.getScriptProperties().getProperty('GH_TOKEN');
  if (!token) throw new Error('GH_TOKEN is not set in Script Properties');
  const res = UrlFetchApp.fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`, {
      method: 'post',
      contentType: 'application/json',
      headers: {Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json'},
      payload: JSON.stringify({ref: 'main'}),
      muteHttpExceptions: true,
    });
  return res.getResponseCode();
}

function test() {
  Logger.log('GitHub replied ' + dispatch() + ' (204 = update started)');
}
