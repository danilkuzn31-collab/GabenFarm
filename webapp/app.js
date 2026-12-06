const tg = window.Telegram?.WebApp;
if (tg) { tg.ready(); tg.expand(); }
let demoBalance = 100;
let selectedCase = "";
let mineActive = false;
let mines = 3;
let opened = new Set();
let multiplier = 1;

function setBalance(v){ demoBalance=v; document.getElementById("balance").textContent=String(v); }
function showPage(name){
  document.querySelectorAll(".page").forEach(p=>p.classList.toggle("active",p.id===`page-${name}`));
  document.querySelectorAll(".nav-btn").forEach(b=>b.classList.toggle("active",b.dataset.page===name));
  window.scrollTo({top:0,behavior:"smooth"});
}
document.querySelectorAll("[data-page]").forEach(b=>b.addEventListener("click",()=>showPage(b.dataset.page)));

document.querySelectorAll(".loot-card").forEach(card=>card.addEventListener("click",()=>{
  selectedCase=card.dataset.case;
  document.querySelectorAll(".loot-card").forEach(c=>c.classList.remove("chosen"));
  card.classList.add("chosen");
  document.getElementById("case-result").textContent=`Выбран кейс «${selectedCase}». Стоимость и содержимое уточним на следующем этапе.`;
}));
document.getElementById("open-case").addEventListener("click",()=>{
  const out=document.getElementById("case-result");
  if(!selectedCase){out.textContent="Сначала выбери кейс.";return;}
  out.textContent=`Демо: выбран кейс «${selectedCase}». Реальная рулетка и выдача предмета будут подключены позже.`;
});

const board=document.getElementById("mines-board");
function drawBoard(){
  board.innerHTML="";
  for(let i=0;i<25;i++){
    const b=document.createElement("button"); b.className="mine-cell"; b.textContent="＋";
    b.addEventListener("click",()=>revealCell(i,b)); board.appendChild(b);
  }
}
function revealCell(i,el){
  if(!mineActive||opened.has(i))return;
  opened.add(i);
  const bomb = (i*7+3)%11===0;
  if(bomb){el.classList.add("boom");el.textContent="✹";mineActive=false;document.getElementById("mines-message").textContent="Демо-раунд завершён. Реальный расчёт результата подключим на сервере.";document.getElementById("mines-cashout").disabled=true;return;}
  el.classList.add("open");el.textContent="◆";multiplier*=1.18;
  document.getElementById("multiplier").textContent="x"+multiplier.toFixed(2);
  document.getElementById("mines-message").textContent="Безопасная клетка! Можно продолжить или забрать демо-выигрыш.";
  document.getElementById("mines-cashout").disabled=false;
}
drawBoard();
document.querySelectorAll("[data-delta]").forEach(b=>b.addEventListener("click",()=>{
  const input=document.getElementById("bet");input.value=Math.max(1,(Number(input.value)||1)+Number(b.dataset.delta));
}));
document.querySelectorAll(".bomb-options button").forEach(b=>b.addEventListener("click",()=>{
  document.querySelectorAll(".bomb-options button").forEach(x=>x.classList.remove("selected"));b.classList.add("selected");mines=Number(b.textContent);
}));
document.getElementById("mines-start").addEventListener("click",()=>{
  const bet=Number(document.getElementById("bet").value)||0;
  if(mineActive){document.getElementById("mines-message").textContent="Сначала заверши текущий раунд.";return;}
  if(bet<=0||bet>demoBalance){document.getElementById("mines-message").textContent="Недостаточно демо-баланса.";return;}
  setBalance(demoBalance-bet);mineActive=true;opened.clear();multiplier=1;drawBoard();
  document.getElementById("multiplier").textContent="x1.00";
  document.getElementById("mines-message").textContent=`Демо-раунд начат: ставка ${bet} G, мин: ${mines}.`;
  document.getElementById("mines-cashout").disabled=true;
});
document.getElementById("mines-cashout").addEventListener("click",()=>{
  if(!mineActive)return;
  const bet=Number(document.getElementById("bet").value)||0;
  const win=Math.floor(bet*multiplier);setBalance(demoBalance+win);mineActive=false;
  document.getElementById("mines-message").textContent=`Демо-выигрыш: ${win} G.`;
  document.getElementById("mines-cashout").disabled=true;
});
document.getElementById("random-btn").addEventListener("click",()=>{
  const cards=["Пока нет выигрыша","Сюрприз!","Попробуй ещё раз","Тебе выпала удача!"];
  document.getElementById("random-copy").textContent=cards[Math.floor(Math.random()*cards.length)]+" — демонстрационный режим.";
});
document.getElementById("upgrade-btn").addEventListener("click",()=>{
  document.getElementById("upgrade-message").textContent="Каталог и расчёт апгрейда будут подключены после уточнения правил оригинала.";
});
