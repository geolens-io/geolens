import { initReportCapture } from '../capture';
import { clearReportEntries, getReportEntries } from '../report-buffer';

const recorded = (message: string) => {
  clearReportEntries();
  window.dispatchEvent(new ErrorEvent('error', { message }));
  return getReportEntries().filter((entry) => entry.source === 'runtime').map((entry) => entry.message);
};

beforeAll(() => initReportCapture());

it.each([
  'ResizeObserver loop completed with undelivered notifications.',
  'ResizeObserver loop limit exceeded',
])('does not record the harmless notice "%s"', (message) => {
  expect(recorded(message)).toEqual([]);
});

it.each([
  "Failed to execute 'observe' on 'ResizeObserver': parameter 1 is not of type 'Element'.",
  'x is not a function',
])('records the page error "%s"', (message) => {
  expect(recorded(message)).toEqual([message]);
});
