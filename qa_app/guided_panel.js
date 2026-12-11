// Runs inside an opaque-origin frame. The stand cannot read or synthesize approvals.
() => {
  document.documentElement.lang = 'ru';
  const style = document.createElement('style');
  style.textContent = `*{box-sizing:border-box}body{margin:0;font:15px/1.35 system-ui,sans-serif;color:#18212b;background:white}
    main{padding:12px 14px;border:1px solid #b4bfca;border-radius:10px}
    strong{display:block;cursor:grab;touch-action:none;user-select:none}strong:active{cursor:grabbing}
    strong::before{content:'⠿';margin-right:6px;color:#687582}
    p{margin:4px 0;overflow-wrap:anywhere;white-space:pre-wrap;max-height:6em;overflow:auto}
    div{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
    button{font:inherit;cursor:pointer;padding:6px 10px;border-radius:6px;background:#f3f5f7;color:inherit;border:1px solid #acb7c2}
    button:first-child{background:#234c72;color:white} [hidden]{display:none}`;
  document.head.append(style);
  const main = document.createElement('main');
  main.setAttribute('aria-label','По шагам с ИИ');
  const title = document.createElement('strong'), message = document.createElement('p'), buttons = document.createElement('div');
  message.setAttribute('role','status');
  main.append(title,message,buttons);
  document.body.append(main);
  let decision;
  return {
    show({number,text,token,phase,canPick,row,total_rows}) {
      decision = null;
      title.textContent = 'По шагам с ИИ · ' + (row ? 'Пункт ' + row + ' из ' + total_rows + ' · ' : '') + 'Шаг ' + number;
      message.textContent = text;
      buttons.replaceChildren();
      buttons.hidden = !token;
      const choices = phase === 'waiting_failed' ? [['retry','Повторить ожидание'],['finish','Открыть черновик']] :
        phase === 'planning_failed' ? [['retry','Повторить предложение'],['finish','Открыть черновик']] :
        phase === 'link_failed' ? [['continue','Продолжить'],['finish','Открыть черновик']] :
        canPick ? [['confirm','Да'],['pick','Выбрать другой элемент']] : [['confirm','Да']];
      if (token) for (const [action,label] of choices) {
        const button = document.createElement('button');
        button.textContent = label;
        button.onclick = event => {
          if (!event.isTrusted || decision) return;
          decision = {action,token};
          for (const item of buttons.children) item.disabled = true;
        };
        buttons.append(button);
      }
      return {height:main.offsetHeight, gripHeight:title.offsetTop+title.offsetHeight};
    },
    take() {const result = decision; decision = null; return result;}
  };
}
