const tg = window.Telegram?.WebApp;
if (tg) { tg.ready(); tg.expand(); }

const CASES = {
  warmup:{name:"Разогрев",price:15}, weapon:{name:"Оружейный",price:50},
  premium:{name:"Премиум",price:100}, secret:{name:"Тайный",price:250},
  dragon:{name:"Драконий",price:500}, legend:{name:"Легенда",price:1000}
};
const clientKey = "puhly_gaben_demo_client";
let clientId = localStorage.getItem(clientKey);
if (!clientId) {
  clientId = "pg_" + crypto.randomUUID().replaceAll("-","");
  localStorage.setItem(clientKey, clientId);
}
let demoBalance = 100;
let selectedCase = "";
let opening = false;
let inventory = [];
let catalog = [];
let selectedInventoryId = null;
let selectedTargetId = null;
let mineGameId = null;
let mineActive = false;
let mines = 3;
let mineOpened = new Set();

function setBalance(v){
  demoBalance = Number(v);
  const el=document.getElementById("balance");
  if(el) el.textContent=String(demoBalance);
  const profile=document.querySelector(".profile-balance");
  if(profile) profile.textContent=`${demoBalance} G`;
}
async function api(url, options={}) {
  const response = await fetch(url, {
    headers: {"Content-Type":"application/json", ...(options.headers||{})},
    ...options
  });
  const data = await response.json().catch(()=>({detail:"Ошибка ответа сервера"}));
  if(!response.ok) throw new Error(data.detail || "Ошибка запроса");
  return data;
}
async function refreshDemoState(){
  try {
    const state=await api(`/api/demo/state?client_id=${encodeURIComponent(clientId)}`);
    setBalance(state.balance);
    inventory = state.inventory || [];
    renderInventory(inventory);
    renderUpgradeInventory();
    renderOwnedGames(state.owned_games || []);
    renderPurchaseHistory(state.purchase_history || []);
    renderSteamGames(lastSteamItems);
    const shopBalance=document.getElementById("shop-balance-value");
    if(shopBalance)shopBalance.textContent=`${state.balance} G`;
  } catch(e) {
    console.error(e);
    const out=document.getElementById("case-result");
    if(out) out.textContent="Не удалось загрузить демо-профиль. Обнови страницу.";
  }
}
function renderInventory(items){
  const root=document.getElementById("inventory-list");
  if(!root) return;
  if(!items.length){root.innerHTML="<small>Предметы появятся после открытия демо-кейса.</small>";return;}
  root.innerHTML=items.map(item=>`
    <div class="inventory-row">
      <span class="inventory-icon">🔫</span>
      <span class="inventory-info"><b>${escapeHtml(item.item_name)}</b><small>${escapeHtml(item.rarity)}</small></span>
      <strong>${Number(item.value)} G</strong>
    </div>`).join("");
}
function escapeHtml(value){
  return String(value).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
function showPage(name){
  document.querySelectorAll(".page").forEach(p=>p.classList.toggle("active",p.id===`page-${name}`));
  document.querySelectorAll(".nav-btn").forEach(b=>b.classList.toggle("active",b.dataset.page===name));
  window.scrollTo({top:0,behavior:"smooth"});
  if(name==="profile" || name==="upgrade") refreshDemoState();
}
document.querySelectorAll("[data-page]").forEach(b=>b.addEventListener("click",()=>showPage(b.dataset.page)));

document.querySelectorAll(".loot-card").forEach(card=>card.addEventListener("click",()=>{
  selectedCase=card.dataset.case;
  document.querySelectorAll(".loot-card").forEach(c=>c.classList.remove("chosen"));
  card.classList.add("chosen");
  document.getElementById("open-case").disabled=false;
  document.getElementById("case-result").textContent=`${CASES[selectedCase].name}: стоимость ${CASES[selectedCase].price} G.`;
  document.getElementById("roulette-track").innerHTML='<div class="roulette-placeholder">Готов к открытию</div>';
}));
function makeRouletteTile(item, extraClass=""){
  return `<div class="roulette-tile ${extraClass}"><span>${item.emoji||"🔫"}</span><b>${escapeHtml(item.name)}</b><small>${Number(item.value)} G</small></div>`;
}
document.getElementById("open-case").addEventListener("click", async()=>{
  const out=document.getElementById("case-result");
  const button=document.getElementById("open-case");
  if(!selectedCase || opening) return;
  opening=true;button.disabled=true;button.textContent="Открываем…";out.textContent="Сервер рассчитывает результат демо-открытия…";
  try{
    const result=await api("/api/demo/open-case",{method:"POST",body:JSON.stringify({client_id:clientId,case_id:selectedCase})});
    setBalance(result.balance);
    const track=document.getElementById("roulette-track");
    const fillers=[];
    const fake=[
      {name:"MP9 | Sand Dashed",value:4,emoji:"🔫"},
      {name:"Glock-18 | High Beam",value:8,emoji:"🔫"},
      {name:"P90 | Freight",value:15,emoji:"🔫"},
      {name:"AK-47 | Slate",value:35,emoji:"🎯"},
      {name:"AWP | Atheris",value:90,emoji:"🎯"}
    ];
    for(let i=0;i<24;i++) fillers.push(fake[i%fake.length]);
    fillers.push(result.prize);
    track.innerHTML=fillers.map((item,i)=>makeRouletteTile(item,i===24?"winning-tile":"")).join("");
    track.classList.remove("spin");void track.offsetWidth;track.classList.add("spin");
    await new Promise(resolve=>setTimeout(resolve,4300));
    out.innerHTML=`Выпало: <b>${escapeHtml(result.prize.name)}</b> · ${escapeHtml(result.prize.rarity)} · <b>${result.prize.value} G</b>. <small>Демо-режим.</small>`;
    await refreshDemoState();
  }catch(e){out.textContent=e.message;}
  finally{opening=false;button.disabled=!selectedCase;button.textContent="Открыть выбранный кейс";}
});

async function loadCatalog(){
  try{
    const data=await api("/api/demo/catalog");
    catalog=data.items||[];
    renderCatalog();
  }catch(e){document.getElementById("upgrade-catalog").textContent=e.message;}
}
function renderUpgradeInventory(){
  const root=document.getElementById("upgrade-inventory");
  if(!root)return;
  if(!inventory.length){root.innerHTML="<small>Инвентарь пуст. Сначала открой демо-кейс.</small>";return;}
  root.innerHTML=inventory.map(item=>`
    <button class="skin-item ${selectedInventoryId===item.id?"selected":""}" data-inventory-id="${item.id}">
      🔫<small>${escapeHtml(item.item_name)}</small><b>${item.value} G</b>
    </button>`).join("");
  root.querySelectorAll("[data-inventory-id]").forEach(btn=>btn.addEventListener("click",()=>{
    selectedInventoryId=Number(btn.dataset.inventoryId);
    renderUpgradeInventory();updateUpgradePreview();
  }));
}
function renderCatalog(){
  const root=document.getElementById("upgrade-catalog");
  if(!root)return;
  const query=(document.getElementById("catalog-search")?.value||"").toLowerCase();
  const sort=document.getElementById("catalog-sort")?.value||"asc";
  const source=inventory.find(x=>x.id===selectedInventoryId);
  let rows=catalog.filter(x=>x.name.toLowerCase().includes(query) && (!source || x.value>source.value));
  rows.sort((a,b)=>sort==="asc"?a.value-b.value:b.value-a.value);
  if(!rows.length){root.innerHTML="<small>Нет целей по выбранному фильтру. Выбери другой предмет или очисти поиск.</small>";return;}
  root.innerHTML=rows.map(item=>`
    <button class="skin-item ${selectedTargetId===item.id?"selected":""}" data-target-id="${escapeHtml(item.id)}">
      ${item.emoji}<small>${escapeHtml(item.name)}</small><b>${item.value} G</b>
    </button>`).join("");
  root.querySelectorAll("[data-target-id]").forEach(btn=>btn.addEventListener("click",()=>{
    selectedTargetId=btn.dataset.targetId;
    renderCatalog();updateUpgradePreview();
  }));
}
function updateUpgradePreview(){
  const source=inventory.find(x=>x.id===selectedInventoryId);
  const target=catalog.find(x=>x.id===selectedTargetId);
  const sourceBox=document.getElementById("upgrade-source-preview");
  const targetBox=document.getElementById("upgrade-target-preview");
  sourceBox.innerHTML=source?`<span>🔫</span><small>${escapeHtml(source.item_name)}</small><b>${source.value} G</b>`:'<span>?</span><small>ТВОЙ ПРЕДМЕТ</small>';
  targetBox.innerHTML=target?`<span>${target.emoji}</span><small>${escapeHtml(target.name)}</small><b>${target.value} G</b>`:'<span>★</span><small>ЦЕЛЬ</small>';
  const chance=source&&target?Math.min(90,source.value/target.value*90):null;
  document.getElementById("upgrade-chance").textContent=chance===null?"—":chance.toFixed(2)+"%";
  const button=document.getElementById("upgrade-btn");
  button.disabled=!(source&&target);
  button.textContent=source&&target?"ПРОВЕСТИ АПГРЕЙД":"Выбери предмет и цель";
  renderCatalog();
}
document.getElementById("catalog-search").addEventListener("input",renderCatalog);
document.getElementById("catalog-sort").addEventListener("change",renderCatalog);
document.getElementById("upgrade-btn").addEventListener("click",async()=>{
  const msg=document.getElementById("upgrade-message");
  const button=document.getElementById("upgrade-btn");
  if(!selectedInventoryId||!selectedTargetId)return;
  button.disabled=true;msg.textContent="Сервер проводит демо-апгрейд…";
  try{
    const result=await api("/api/demo/upgrade",{method:"POST",body:JSON.stringify({
      client_id:clientId,inventory_id:selectedInventoryId,target_id:selectedTargetId
    })});
    msg.innerHTML=result.won
      ?`УСПЕХ! Получен <b>${escapeHtml(result.target.name)}</b> за ${result.target.value} G. Шанс был ${result.chance}%.`
      :`Неудача. Предмет ${escapeHtml(result.source.name)} сгорел. Шанс был ${result.chance}%.`;
    selectedInventoryId=null;selectedTargetId=null;
    await refreshDemoState();updateUpgradePreview();
  }catch(e){msg.textContent=e.message;}
  finally{button.disabled=!(selectedInventoryId&&selectedTargetId);}
});
loadCatalog();

const board=document.getElementById("mines-board");
function drawBoard(){
  board.innerHTML="";
  for(let i=0;i<25;i++){
    const b=document.createElement("button");
    b.className="mine-cell";b.textContent=mineOpened.has(i)?"◆":"＋";
    if(mineOpened.has(i))b.classList.add("open");
    b.disabled=!mineActive||mineOpened.has(i);
    b.addEventListener("click",()=>revealCell(i,b));
    board.appendChild(b);
  }
}
async function revealCell(i,el){
  if(!mineActive||mineOpened.has(i)||!mineGameId)return;
  el.disabled=true;
  try{
    const result=await api("/api/demo/mines/reveal",{method:"POST",body:JSON.stringify({client_id:clientId,game_id:mineGameId,cell:i})});
    mineOpened=new Set(result.opened||[]);
    if(result.hit){
      mineActive=false;setBalance(result.balance);
      drawBoard();
      (result.mine_cells||[]).forEach(n=>{const cell=board.children[n];if(cell){cell.classList.add("boom");cell.textContent="✹";}});
      document.getElementById("mines-message").textContent="Бомба! Демо-ставка потеряна.";
      document.getElementById("mines-cashout").disabled=true;
      document.getElementById("mines-start").disabled=false;
    }else{
      document.getElementById("multiplier").textContent="x"+Number(result.multiplier).toFixed(2);
      document.getElementById("mines-message").textContent="Безопасная клетка! Можешь открыть ещё или забрать выигрыш.";
      document.getElementById("mines-cashout").disabled=false;
      drawBoard();
    }
  }catch(e){document.getElementById("mines-message").textContent=e.message;el.disabled=false;}
}
drawBoard();
document.querySelectorAll("[data-delta]").forEach(b=>b.addEventListener("click",()=>{
  const input=document.getElementById("bet");input.value=Math.max(1,(Number(input.value)||1)+Number(b.dataset.delta));
}));
document.querySelectorAll(".bomb-options button").forEach(b=>b.addEventListener("click",()=>{
  document.querySelectorAll(".bomb-options button").forEach(x=>x.classList.remove("selected"));
  b.classList.add("selected");mines=Number(b.textContent);
}));
document.getElementById("mines-start").addEventListener("click",async()=>{
  const bet=Number(document.getElementById("bet").value)||0;
  const msg=document.getElementById("mines-message");
  if(mineActive){msg.textContent="Сначала заверши текущий раунд.";return;}
  if(bet<=0||bet>demoBalance){msg.textContent="Недостаточно демо-баланса.";return;}
  const button=document.getElementById("mines-start");button.disabled=true;
  try{
    const result=await api("/api/demo/mines/start",{method:"POST",body:JSON.stringify({client_id:clientId,bet,mines})});
    mineGameId=result.game_id;mineActive=true;mineOpened.clear();setBalance(result.balance);
    document.getElementById("multiplier").textContent="x1.00";
    document.getElementById("mines-cashout").disabled=true;
    msg.textContent=`Раунд начат: ставка ${bet} G, мин: ${mines}. Удачи!`;
    drawBoard();
  }catch(e){msg.textContent=e.message;}
  finally{button.disabled=mineActive;}
});
document.getElementById("mines-cashout").addEventListener("click",async()=>{
  if(!mineActive||!mineGameId)return;
  const button=document.getElementById("mines-cashout");button.disabled=true;
  try{
    const result=await api("/api/demo/mines/cashout",{method:"POST",body:JSON.stringify({client_id:clientId,game_id:mineGameId})});
    mineActive=false;setBalance(result.balance);
    document.getElementById("mines-message").textContent=`Забрано ${result.payout} G · множитель x${Number(result.multiplier).toFixed(2)}.`;
    document.getElementById("mines-start").disabled=false;drawBoard();
  }catch(e){document.getElementById("mines-message").textContent=e.message;button.disabled=false;}
});
document.getElementById("random-btn").addEventListener("click",()=>{
  const cards=["Пока нет выигрыша","Сюрприз!","Попробуй ещё раз","Тебе выпала удача!"];
  document.getElementById("random-copy").textContent=cards[Math.floor(Math.random()*cards.length)]+" — демонстрационный режим.";
});
refreshDemoState();


// Stage 5 — real Steam catalog preview (purchase is intentionally disabled).
const steamGrid = document.getElementById("steam-game-grid");
const steamStatus = document.getElementById("steam-store-status");
const steamSearchInput = document.getElementById("steam-search");
let activeSteamQuery = "popular";
let steamRequestNumber = 0;
function openSteamLink(url){
  if (tg?.openLink) tg.openLink(url);
  else window.open(url,"_blank","noopener,noreferrer");
}
let lastSteamItems = [];
let ownedSteamIds = new Set();
function renderOwnedGames(items){
  const root=document.getElementById("owned-games-list");
  if(!root)return;
  ownedSteamIds=new Set(items.map(x=>Number(x.app_id)));
  if(!items.length){root.innerHTML="<small>Купленных игр пока нет.</small>";return;}
  root.innerHTML=items.map(game=>`<div class="owned-game-row"><b>${escapeHtml(game.game_name)}</b><span>${Number(game.price_g)} G</span></div>`).join("");
}
function renderPurchaseHistory(items){
  const root=document.getElementById("game-purchase-history");
  if(!root)return;
  if(!items.length){root.innerHTML="<small>Покупок пока нет.</small>";return;}
  root.innerHTML=items.map(item=>`<div class="purchase-history-row"><span><b>${escapeHtml(item.game_name)}</b><small>${escapeHtml(item.created_at)}</small></span><strong>−${Number(item.amount_g)} G</strong></div>`).join("");
}
function renderSteamGames(items){
  if(!steamGrid) return;
  if(!items.length){steamGrid.innerHTML='<div class="store-empty">По этому запросу игры не найдены.</div>';return;}
  steamGrid.innerHTML=items.map(game=>{
    const owned=ownedSteamIds.has(Number(game.app_id));
    const hasPrice=Number.isFinite(Number(game.price_cents)) || game.price_cents===0;
    const priceG=game.price_cents===null || game.price_cents===undefined ? null : Math.ceil(Number(game.price_cents)/100);
    const priceLabel=priceG===null ? 'Цена недоступна' : `${priceG} G`;
    return `<div class="steam-game-row"><img class="steam-game-thumb" src="${escapeHtml(game.image||game.header_image||'')}" alt="" loading="lazy" onerror="this.style.visibility='hidden'"><div class="steam-game-main"><b>${escapeHtml(game.name)}</b><span>${escapeHtml(priceLabel)}</span></div><button class="steam-buy-btn" data-app-id="${Number(game.app_id)}" ${owned||priceG===null?'disabled':''}>${owned?'Куплено':priceG===null?'Недоступно':'Купить'}</button></div>`;
  }).join("");
  steamGrid.querySelectorAll('[data-app-id]').forEach(button=>button.addEventListener('click',()=>buySteamGame(Number(button.dataset.appId),button)));
}
async function buySteamGame(appId,button){
  if(!Number.isInteger(appId)||appId<1)return;
  button.disabled=true;button.textContent="Покупка…";
  try{
    const result=await api('/api/demo/steam/purchase',{method:'POST',body:JSON.stringify({client_id:clientId,app_id:appId})});
    setBalance(result.balance);
    steamStatus.textContent=`${result.game.name} добавлена в демо-инвентарь за ${result.charged_g} G.`;
    await refreshDemoState();
  }catch(error){
    steamStatus.textContent=error.message;
    button.disabled=false;button.textContent="Купить";
  }
}
async function loadSteamStore(query=activeSteamQuery){
  if(!steamGrid) return;
  activeSteamQuery=query;
  const requestId=++steamRequestNumber;
  steamStatus.textContent="Загружаем игры из Steam…";
  steamGrid.innerHTML="";
  try{
    const result=await api(`/api/steam/search?q=${encodeURIComponent(query)}`);
    if(requestId!==steamRequestNumber)return;
    lastSteamItems=result.items||[];
    renderSteamGames(lastSteamItems);
    steamStatus.textContent=`Найдено игр: ${(result.items||[]).length} · регион цен: ${(result.country||'').toUpperCase()}`;
  }catch(error){
    if(requestId!==steamRequestNumber)return;
    steamStatus.textContent=error.message;
    steamGrid.innerHTML='<div class="store-empty">Не удалось загрузить каталог. Проверь соединение и попробуй ещё раз.</div>';
  }
}
document.querySelectorAll("#steam-categories [data-query]").forEach(button=>button.addEventListener("click",()=>{
  document.querySelectorAll("#steam-categories [data-query]").forEach(x=>x.classList.toggle("active",x===button));
  steamSearchInput.value="";
  loadSteamStore(button.dataset.query);
}));
document.getElementById("steam-search-btn")?.addEventListener("click",()=>{
  const q=steamSearchInput.value.trim();
  if(!q)return;
  document.querySelectorAll("#steam-categories [data-query]").forEach(x=>x.classList.remove("active"));
  loadSteamStore(q);
});
steamSearchInput?.addEventListener("keydown",event=>{
  if(event.key==="Enter")document.getElementById("steam-search-btn").click();
});
loadSteamStore();


// Stage 7 polish: subtle Telegram haptics and one-time entrance state.
document.querySelectorAll(".nav-btn, .game-card, .loot-card").forEach(el=>{
  el.addEventListener("click",()=>{try{tg?.HapticFeedback?.selectionChanged?.()}catch(_){}});
});
document.addEventListener("visibilitychange",()=>{if(!document.hidden)refreshDemoState()});
