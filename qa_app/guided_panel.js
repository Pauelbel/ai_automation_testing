// Runs inside an opaque-origin frame. The stand cannot read or synthesize approvals.
() => {
  document.documentElement.lang = 'ru';
  const style = document.createElement('style');
  style.textContent = `*{box-sizing:border-box}body{margin:0;font:15px/1.35 system-ui,sans-serif;color:#18212b;background:white}
    main{padding:12px 14px;border:1px solid #3b82f6;border-radius:10px}
    strong{display:block;cursor:grab;touch-action:none;user-select:none}strong:active{cursor:grabbing}
    strong::before{content:'⠿';margin-right:6px;color:#687582}
    p{margin:4px 0;overflow-wrap:anywhere;white-space:pre-wrap;max-height:6em;overflow:auto}
    label{display:block;color:#444;font-size:13px;font-weight:600;margin:8px 0}
    select{display:block;margin-top:4px;width:100%;font:14px system-ui;padding:7px;border:1px solid #acb7c2;border-radius:6px;background:white;text-overflow:ellipsis}
    button:disabled{opacity:.5;cursor:default}
    div{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
    button{font:inherit;cursor:pointer;padding:6px 10px;border-radius:6px;background:#f3f5f7;color:inherit;border:1px solid #acb7c2}
    button:first-child{background:#234c72;color:white} [hidden]{display:none}`;
  document.head.append(style);
  const main = document.createElement('main');
  main.setAttribute('aria-label','По шагам с ИИ');
  const title = document.createElement('strong'), message = document.createElement('p'), buttons = document.createElement('div');
  message.setAttribute('role','status');
  const field = document.createElement('label'), picker = document.createElement('select');
  field.textContent = 'Переменная проекта';
  picker.setAttribute('aria-label','Переменная проекта');
  field.append(picker);
  main.append(title,message,field,buttons);
  document.body.append(main);
  let decision;
  return {
    show({number,text,token,phase,canPick,row,total_rows,variables=[],needsVariable=false}) {
      decision = null;
      title.textContent = 'По шагам с ИИ · ' + (row ? 'Пункт ' + row + ' из ' + total_rows + ' · ' : '') + 'Шаг ' + number;
      message.textContent = text;
      field.hidden = !needsVariable && !variables.length;
      picker.replaceChildren();
      picker.disabled = !variables.length;
      picker.onchange = null;
      if (!field.hidden) {
        const prompt = !needsVariable ? 'Оставить значение из сценария' :
                       variables.length ? 'Выбери переменную' : 'Нет переменных в проекте';
        picker.add(new Option(prompt,''));
        variables.forEach((name,index) => picker.add(new Option(name,String(index))));
        if (!variables.length) message.textContent += '\nДобавь переменные в настройках проекта и обнови список.';
      }
      buttons.replaceChildren();
      buttons.hidden = !token;
      const choices = phase === 'waiting_failed' ? [['retry','Повторить ожидание'],['finish','Открыть черновик']] :
        phase === 'planning_failed' ? [['retry','Повторить предложение'],['finish','Открыть черновик']] :
        phase === 'link_failed' ? [['continue','Продолжить'],['finish','Открыть черновик']] :
        canPick ? [['confirm','Да'],['pick','Выбрать другой элемент']] : [['confirm','Да']];
      if (needsVariable && !variables.length) choices.unshift(['refresh_variables','Обновить список']);
      if (token) for (const [action,label] of choices) {
        if (action === 'confirm' && needsVariable && !variables.length) continue;
        const button = document.createElement('button');
        button.textContent = label;
        if (action === 'confirm' && !field.hidden) {
          picker.onchange = () => {
            button.textContent = needsVariable || picker.value !== '' ? 'Подставить' : label;
            button.disabled = needsVariable && picker.value === '';
          };
          picker.onchange();
        }
        button.onclick = event => {
          if (!event.isTrusted || decision) return;
          decision = {action,token};
          if (action === 'confirm' && picker.value !== '') decision.variable = Number(picker.value);
          picker.disabled = true;
          for (const item of buttons.children) item.disabled = true;
        };
        buttons.append(button);
      }
      return {height:main.offsetHeight, gripHeight:title.offsetTop+title.offsetHeight};
    },
    take() {const result = decision; decision = null; return result;}
  };
}
