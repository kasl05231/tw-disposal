/**
 * Google Apps Script: start GitHub workflows on time (Taipei time). One script for both sites:
 *   tw-disposal (處置股):  weekdays 19:25-19:44, retry 20:15-20:34
 *   captain-j (艦長 J):    every day, every 2 hours 08:00-22:00 (first 20 minutes of the hour)
 *
 * Why not GitHub's own schedule: it often ran many hours late.
 * Why not an Apps Script "daily at 19:00" trigger: it fires any time in 19:00-19:59.
 * So a trigger runs tick() every 10 minutes, and each job starts at most once per time slot.
 *
 * Setup (once):
 *   1. Project Settings > Script Properties: add GH_TOKEN = a GitHub fine-grained token for
 *      repos kasl05231/tw-disposal and kasl05231/captain-j only, permission "Actions: Read and write".
 *   2. Run setup() once and allow the permissions it asks for.
 *   3. Run test() once: it starts both workflows now and logs GitHub's replies (204 = OK).
 */

const TZ = 'Asia/Taipei';
const JOBS = [
  // name, repo, workflow file, weekdays only?, time slots as [from, to] in HHMM
  {name: 'disposal', repo: 'kasl05231/tw-disposal', file: 'update.yml', weekdays: true,
   slots: [[1925, 1944], [2015, 2034]]},
  {name: 'captain', repo: 'kasl05231/captain-j', file: 'captain.yml', weekdays: false,
   slots: [8, 10, 12, 14, 16, 18, 20, 22].map(h => [h * 100, h * 100 + 19])},
];

function setup() {
  // remove old triggers of this script, then run tick() every 10 minutes
  ScriptApp.getProjectTriggers().forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('tick').timeBased().everyMinutes(10).create();
  Logger.log('Trigger set: tick() every 10 minutes');
}

function tick() {
  const now = new Date();
  const day = Number(Utilities.formatDate(now, TZ, 'u'));   // 1 = Monday ... 7 = Sunday
  const hhmm = Number(Utilities.formatDate(now, TZ, 'HHmm'));
  const date = Utilities.formatDate(now, TZ, 'yyyyMMdd');
  const props = PropertiesService.getScriptProperties();
  for (const job of JOBS) {
    if (job.weekdays && day > 5) continue;
    const slot = job.slots.find(([from, to]) => hhmm >= from && hhmm <= to);
    if (!slot) continue;
    const key = `done_${job.name}_${slot[0]}`;
    if (props.getProperty(key) === date) continue;          // already started in this slot today
    const code = dispatch(job);
    Logger.log(`${date} ${hhmm} ${job.name}: GitHub replied ${code}`);
    if (code === 204) props.setProperty(key, date);         // if it failed, the next tick tries again
  }
}

function dispatch(job) {
  const token = PropertiesService.getScriptProperties().getProperty('GH_TOKEN');
  if (!token) throw new Error('GH_TOKEN is not set in Script Properties');
  const res = UrlFetchApp.fetch(
    `https://api.github.com/repos/${job.repo}/actions/workflows/${job.file}/dispatches`, {
      method: 'post',
      contentType: 'application/json',
      headers: {Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json'},
      payload: JSON.stringify({ref: 'main'}),
      muteHttpExceptions: true,
    });
  return res.getResponseCode();
}

function test() {
  JOBS.forEach(job => Logger.log(`${job.name}: GitHub replied ${dispatch(job)} (204 = started)`));
}
