const run = JSON.parse(document.getElementById('run-data').textContent);
document.querySelector('h1').textContent = run.project;
document.title = run.project + ' · Прогон #' + run.id;
for (const test of run.tests) {
  const row = document.createElement('p');
  row.textContent = test.name + ' · ' + (test.status === 'passed' ? 'Пройден' : 'Упал');
  document.querySelector('main').append(row);
}
