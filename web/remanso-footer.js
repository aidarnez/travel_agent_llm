// Shared by the public site, planner and public documents.
window.RemansoFooter = function({documents=false,compact=false}={}){
  const sections=[
    ['privacy','Обработка персональных данных'],
    ['terms','Условия использования'],
    ['cookies','Файлы cookie'],
    ['sources','Источники'],
    ['contacts','О сервисе']
  ];
  const short={privacy:'Персональные данные',terms:'Условия',cookies:'Cookie'};
  const links=sections.map(([id,title])=>`<a href="${documents?'':'/legal.html'}#${id}"${documents?'':' target="_blank" rel="noopener"'} aria-label="${title}">${compact&&short[id]||title}</a>`).join('');
  return `<footer class="rm-legal-footer${compact?' rm-footer-compact':''}" aria-label="Правовая информация и контакты">
    <div class="rm-footer-inner"><b>© ${new Date().getFullYear()} Remanso</b>${links}<a href="mailto:support@remanso.ru">support@remanso.ru</a></div>
  </footer>`;
};
