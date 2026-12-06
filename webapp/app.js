const tg = window.Telegram?.WebApp;
if (tg) { tg.ready(); tg.expand(); }

const CASES = {
  warmup:{name:"Разогрев",price:15}, weapon:{name:"Оружейный",price:50},
  premium:{name:"Премиум",price:100}, secret:{name:"Тайный",price:250},
  dragon:{name:"Драконий",price:500}, legend:{name:"Легенда",price:1000}
};
const telegramInitData = tg?.initData || "";
let clientId = null;
let telegramUser = null;
let demoBalance = 0;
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
let adminAccess = false;
let adminAccessChecked = false;

function setBalance(v){
  demoBalance = Number(v);
  const el=document.getElementById("balance");
  if(el) el.textContent=String(demoBalance);
  const profile=document.querySelector(".profile-balance");
  if(profile) profile.textContent=`${demoBalance} G`;
}
async function api(url, options={}) {
  const response = await fetch(url, {
    ...options,
    headers: {"Content-Type":"application/json", ...(telegramInitData ? {"X-Telegram-Init-Data":telegramInitData} : {}), ...(options.headers||{})}
  });
  const data = await response.json().catch(()=>({detail:"Ошибка ответа сервера"}));
  if(!response.ok) throw new Error(data.detail || "Ошибка запроса");
  return data;
}
async function refreshDemoState(){
  try {
    const state=await api(`/api/demo/state?client_id=${encodeURIComponent(clientId)}`);
    setBalance(state.balance);
    if(telegramUser){
      const avatar=document.getElementById("top-avatar");
      const fallback=document.getElementById("top-avatar-fallback");
      const profilePhoto=telegramUser.photo_url || "";
      const initials=(telegramUser.first_name || telegramUser.username || "PG").trim().slice(0,1).toUpperCase();
      if(avatar && profilePhoto){avatar.src=profilePhoto;avatar.hidden=false;if(fallback)fallback.hidden=true;}
      else if(fallback){fallback.hidden=false;fallback.textContent=initials;}
      const profileAvatar=document.getElementById("profile-avatar");
      if(profileAvatar){
        if(profilePhoto) profileAvatar.innerHTML=`<img src="${escapeHtml(profilePhoto)}" alt="Аватар">`;
        else profileAvatar.innerHTML=`<span>${escapeHtml(initials)}</span>`;
      }
      const name=document.getElementById("username");
      const id=document.querySelector("#page-profile .profile-card small");
      if(name)name.textContent=telegramUser.username?`@${telegramUser.username}`:telegramUser.first_name;
      if(id)id.textContent=`Telegram ID: ${telegramUser.id}`;
    }
    inventory = state.inventory || [];
    renderInventory(inventory);
    renderUpgradeInventory();
    renderOwnedGames(state.owned_games || []);
    renderPurchaseHistory(state.purchase_history || []);
    renderBalanceTransactions(state.transactions || []);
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
      <span class="inventory-icon">${item.image_url?`<img src="${escapeHtml(item.image_url)}" loading="lazy" alt="">`:'<span class="weapon-fallback">CS2</span>'}</span>
      <span class="inventory-info"><b>${escapeHtml(item.item_name)}</b><small>${escapeHtml(item.rarity)}</small></span>
      <strong>${Number(item.value)} G</strong>
    </div>`).join("");
}
function escapeHtml(value){
  return String(value).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
async function checkAdminAccess(force=false){
  if(adminAccessChecked && !force) return adminAccess;
  adminAccessChecked=true;
  adminAccess=false;
  const link=document.getElementById("admin-drawer-link");
  try{
    if(!telegramInitData) throw new Error("Telegram initData отсутствует");
    const result=await api("/api/admin/me");
    adminAccess=result.is_admin===true;
  }catch(_){ adminAccess=false; }
  if(link) link.hidden=!adminAccess;
  return adminAccess;
}
async function showPage(name){
  if(name==="admin"){
    const allowed=await checkAdminAccess(true);
    if(!allowed){
      document.getElementById("admin-denied")?.removeAttribute("hidden");
      name="home";
    }else{
      document.getElementById("admin-denied")?.setAttribute("hidden","");
      await loadAdminPanel();
    }
  }
  document.querySelectorAll(".page").forEach(p=>p.classList.toggle("active",p.id===`page-${name}`));
  document.querySelectorAll(".nav-btn").forEach(b=>b.classList.toggle("active",b.dataset.page===name));
  closeAvatarDrawer();
  window.scrollTo({top:0,behavior:"smooth"});
  if(name==="profile" || name==="upgrade") refreshDemoState();
}
document.querySelectorAll("[data-page]").forEach(b=>b.addEventListener("click",()=>showPage(b.dataset.page)));
const quickMenu=document.getElementById("quick-menu");
const quickMenuBackdrop=document.getElementById("quick-menu-backdrop");
function closeQuickMenu(){if(quickMenu)quickMenu.hidden=true;if(quickMenuBackdrop)quickMenuBackdrop.hidden=true;}
document.getElementById("header-hamburger")?.addEventListener("click",()=>{
  if(!quickMenu||!quickMenuBackdrop)return;
  const opening=quickMenu.hidden;
  quickMenu.hidden=!opening;quickMenuBackdrop.hidden=!opening;
});
quickMenuBackdrop?.addEventListener("click",closeQuickMenu);
quickMenu?.querySelectorAll("[data-page]").forEach(b=>b.addEventListener("click",closeQuickMenu));


const avatarToggle=document.getElementById("avatar-menu-toggle");
const avatarDrawer=document.getElementById("avatar-drawer");
const avatarBackdrop=document.getElementById("avatar-drawer-backdrop");
function openAvatarDrawer(){
  if(!avatarDrawer||!avatarBackdrop)return;
  avatarDrawer.hidden=false;avatarBackdrop.hidden=false;
  avatarToggle?.setAttribute("aria-expanded","true");
  requestAnimationFrame(()=>avatarDrawer.classList.add("open"));
  checkAdminAccess();
}
function closeAvatarDrawer(){
  if(!avatarDrawer||!avatarBackdrop)return;
  avatarDrawer.classList.remove("open");avatarToggle?.setAttribute("aria-expanded","false");
  window.setTimeout(()=>{if(!avatarDrawer.classList.contains("open")){avatarDrawer.hidden=true;avatarBackdrop.hidden=true;}},180);
}
avatarToggle?.addEventListener("click",()=>avatarDrawer?.hidden?openAvatarDrawer():closeAvatarDrawer());
document.getElementById("avatar-drawer-close")?.addEventListener("click",closeAvatarDrawer);
avatarBackdrop?.addEventListener("click",closeAvatarDrawer);

document.querySelectorAll(".loot-card").forEach(card=>card.addEventListener("click",()=>{
  selectedCase=card.dataset.case;
  document.querySelectorAll(".loot-card").forEach(c=>c.classList.remove("chosen"));
  card.classList.add("chosen");
  document.getElementById("open-case").disabled=false;
  document.getElementById("case-result").textContent=`${CASES[selectedCase].name}: стоимость ${CASES[selectedCase].price} G.`;
  document.getElementById("roulette-track").innerHTML='<div class="roulette-placeholder">Готов к открытию</div>';
}));
async function loadRealCaseArtwork(){
  try{
    const data=await api("/api/demo/cases");
    const root=document.getElementById("case-grid");if(!root)return;
    const ids=Object.keys(CASES);
    const rows=(data.items||[]).slice(0,ids.length);
    if(!rows.length)return;
    root.innerHTML=ids.map((id,i)=>{
      const crate=rows[i]||rows[0];
      return `<button class="loot-card" data-case="${id}"><div class="loot-art"><img src="${escapeHtml(crate.image)}" alt="" loading="lazy"></div><b>${escapeHtml(crate.name||CASES[id].name)}</b><small>${CASES[id].price.toLocaleString("ru-RU")} G</small></button>`;
    }).join("");
    root.querySelectorAll(".loot-card").forEach(card=>card.addEventListener("click",()=>{
      selectedCase=card.dataset.case;root.querySelectorAll(".loot-card").forEach(c=>c.classList.toggle("chosen",c===card));
      document.getElementById("open-case").disabled=false;
      document.getElementById("case-result").textContent=`${card.querySelector("b").textContent}: ${CASES[selectedCase].price} G`;
      document.getElementById("roulette-track").innerHTML='<div class="roulette-placeholder">Готов к открытию</div>';
    }));
  }catch(error){console.warn("CS2 crate images unavailable",error);}
}
loadRealCaseArtwork();
function makeRouletteTile(item, extraClass=""){
  const image=item.image||item.image_url||"";
  return `<div class="roulette-tile ${extraClass}"><span class="roulette-image">${image?`<img src="${escapeHtml(image)}" alt="" loading="lazy">`:'<b>CS2</b>'}</span><b>${escapeHtml(item.name)}</b><small>${Number(item.value)} G</small></div>`;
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
    const pool=catalog.length?catalog:[];
    for(let i=0;i<28;i++){
      const item=pool.length?pool[(i*37+11)%pool.length]:result.prize;
      fillers.push(item);
    }
    fillers.push(result.prize);
    track.innerHTML=fillers.map((item,i)=>makeRouletteTile(item,i===24?"winning-tile":"")).join("");
    track.classList.remove("spin");void track.offsetWidth;track.classList.add("spin");
    await new Promise(resolve=>setTimeout(resolve,4300));
    out.innerHTML=`Выпало: <b>${escapeHtml(result.prize.name)}</b> · ${escapeHtml(result.prize.rarity)} · <b>${result.prize.value} G</b>. <small>Демо-режим.</small>`;
    await refreshDemoState();
  }catch(e){out.textContent=e.message;}
  finally{opening=false;button.disabled=!selectedCase;button.textContent="Открыть выбранный кейс";}
});

function renderAuthenticBannerSkins(){
  if(!Array.isArray(catalog)||!catalog.length)return;
  const exact=(name)=>catalog.find(x=>(x.name||'').toLowerCase()===name.toLowerCase() && x.image) || null;
  const fallback=(weapon,excluded=[])=>catalog.find(x=>x.image && (x.name||'').toLowerCase().startsWith(weapon.toLowerCase()+' | ') && !excluded.includes((x.name||'').toLowerCase())) || null;
  const pick=(name,weapon)=>exact(name)||fallback(weapon);
  const sets={
    'banner-cases-skins':[
      pick('AK-47 | Neon Revolution','AK-47'),
      pick('AWP | Asiimov','AWP'),
      pick('Desert Eagle | Printstream','Desert Eagle')
    ],
    'banner-upgrade-skins':[
      pick('M4A1-S | Printstream','M4A1-S'),
      pick('AK-47 | Fire Serpent','AK-47')
    ],
    'banner-random-skins':[
      pick('AWP | Dragon Lore','AWP'),
      pick('USP-S | Kill Confirmed','USP-S'),
      pick('AK-47 | Neon Revolution','AK-47')
    ]
  };
  Object.entries(sets).forEach(([id,items])=>{
    const root=document.getElementById(id);if(!root)return;
    const valid=items.filter((item,index,array)=>item&&item.image&&array.findIndex(x=>x?.id===item.id)===index);
    root.innerHTML=valid.map(item=>`<img class="real-skin" src="${escapeHtml(item.image)}" alt="${escapeHtml(item.name)}" title="${escapeHtml(item.name)}" loading="eager" decoding="async" referrerpolicy="no-referrer">`).join('');
  });
}
async function loadCatalog(){
  try{
    const data=await api("/api/demo/catalog");
    catalog=data.items||[];
    renderCatalog();
    renderAuthenticBannerSkins();
  }catch(e){document.getElementById("upgrade-catalog").textContent=e.message;}
}
function renderUpgradeInventory(){
  const root=document.getElementById("upgrade-inventory");
  if(!root)return;
  if(!inventory.length){root.innerHTML="<small>Инвентарь пуст. Сначала открой демо-кейс.</small>";return;}
  root.innerHTML=inventory.map(item=>`
    <button class="skin-item ${selectedInventoryId===item.id?"selected":""}" data-inventory-id="${item.id}">
      <span class="skin-image">${item.image_url?`<img src="${escapeHtml(item.image_url)}" alt="" loading="lazy">`:'CS2'}</span><small>${escapeHtml(item.item_name)}</small><b>${item.value} G</b>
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
  root.innerHTML=rows.slice(0,120).map(item=>`
    <button class="skin-item ${selectedTargetId===item.id?"selected":""}" data-target-id="${escapeHtml(item.id)}">
      <span class="skin-image">${item.image?`<img src="${escapeHtml(item.image)}" alt="" loading="lazy">`:'CS2'}</span><small>${escapeHtml(item.name)}</small><b>${item.value} G</b>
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
  sourceBox.innerHTML=source?`${source.image_url?`<img src="${escapeHtml(source.image_url)}" alt="">`:'<span>CS2</span>'}<small>${escapeHtml(source.item_name)}</small><b>${source.value} G</b>`:'<span>?</span><small>ТВОЙ ПРЕДМЕТ</small>';
  targetBox.innerHTML=target?`${target.image?`<img src="${escapeHtml(target.image)}" alt="">`:'<span>CS2</span>'}<small>${escapeHtml(target.name)}</small><b>${target.value} G</b>`:'<span>★</span><small>ЦЕЛЬ</small>';
  const chance=source&&target?Math.min(90,source.value/target.value*90):null;
  document.getElementById("upgrade-chance").textContent=chance===null?"—":chance.toFixed(2)+"%";
  const stage=document.querySelector(".upgrade-stage");if(stage)stage.style.setProperty("--upgrade-chance",`${chance||0}%`);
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
// Telegram account initialization runs after all UI functions are declared.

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
  const featured=document.getElementById("home-steam-featured");
  if(featured && items.length){
    featured.innerHTML=items.slice(0,8).map(game=>`<button class="home-steam-tile" data-steam-open="${Number(game.app_id)}"><img src="${escapeHtml(game.header_image||game.image||'')}" alt="" loading="lazy"><b>${escapeHtml(game.name)}</b></button>`).join("");
    featured.querySelectorAll("[data-steam-open]").forEach(tile=>tile.addEventListener("click",()=>showPage("shop")));
  }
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
document.addEventListener("visibilitychange",()=>{if(!document.hidden&&clientId)refreshDemoState()});


// Telegram Stars top-up: 1 Star = 15 G, exactly as shown in the supplied reference.
const STARS_RATE = 15;
let selectedStars = 250;
const starsPackages = [50,100,250,500,1000,2500];
const starsAmountInput = document.getElementById("stars-custom-amount");
const starsPayButton = document.getElementById("stars-pay-button");
const starsSummary = document.getElementById("stars-summary");
function formatInt(n){return Number(n).toLocaleString("ru-RU");}
function currentStarsAmount(){
  const raw=starsAmountInput?.value?.trim()||"";
  return raw!==""?Math.floor(Number(raw)):selectedStars;
}
function updateStarsSummary(){
  const amount=currentStarsAmount();
  const valid=Number.isInteger(amount)&&amount>=1&&amount<=10000;
  const credit=valid?amount*STARS_RATE:0;
  if(starsSummary)starsSummary.innerHTML=valid?`${formatInt(amount*STARS_RATE)} G <span>+ 0 G</span> = <b>${formatInt(credit)} G</b>`:"Укажи количество от 1 до 10 000 ⭐";
  if(starsPayButton){starsPayButton.disabled=!valid||!clientId;starsPayButton.textContent=valid?`Оплатить ${formatInt(amount)} ⭐`:"Укажи количество ⭐";}
  document.querySelectorAll("[data-stars-package]").forEach(b=>b.classList.toggle("selected",!starsAmountInput?.value&&Number(b.dataset.starsPackage)===selectedStars));
}
document.querySelectorAll("[data-stars-package]").forEach(button=>button.addEventListener("click",()=>{
  selectedStars=Number(button.dataset.starsPackage);if(starsAmountInput)starsAmountInput.value="";updateStarsSummary();
}));
starsAmountInput?.addEventListener("input",()=>{if(starsAmountInput.value)document.querySelectorAll("[data-stars-package]").forEach(b=>b.classList.remove("selected"));updateStarsSummary();});
starsPayButton?.addEventListener("click",async()=>{
  const stars=currentStarsAmount();
  if(!clientId||!telegramInitData){alert("Открой Mini App через Telegram.");return;}
  starsPayButton.disabled=true;starsPayButton.textContent="Создаём счёт…";
  try{
    const result=await api("/api/stars/create-invoice",{method:"POST",body:JSON.stringify({stars,promo_code:document.getElementById("stars-promo")?.value.trim()||""})});
    if(tg?.openInvoice){
      tg.openInvoice(result.invoice_url,async(status)=>{
        if(status==="paid"){
          starsPayButton.textContent="Проверяем зачисление…";
          for(let i=0;i<5;i++){await new Promise(r=>setTimeout(r,900));await refreshDemoState();}
          const msg=document.getElementById("stars-payment-status");if(msg)msg.textContent=`Оплата подтверждена. Начислено ${formatInt(result.credit_g)} G.`;
        }else if(status==="failed"){
          const msg=document.getElementById("stars-payment-status");if(msg)msg.textContent="Платёж не прошёл. Попробуй ещё раз.";
        }else if(status==="cancelled"){
          const msg=document.getElementById("stars-payment-status");if(msg)msg.textContent="Оплата отменена.";
        }
        updateStarsSummary();
      });
    }else{
      window.location.href=result.invoice_url;
    }
  }catch(error){
    const msg=document.getElementById("stars-payment-status");if(msg)msg.textContent=error.message;
    updateStarsSummary();
  }
});
updateStarsSummary();


function renderBalanceTransactions(items){
  const root=document.getElementById("balance-transactions");if(!root)return;
  if(!items.length){root.innerHTML="<small>Операций пока нет.</small>";return;}
  root.innerHTML=items.map(x=>{const amount=Number(x.amount_g)||0;const sign=amount>0?"+":"";const cls=amount>=0?"positive":"negative";return `<div class="transaction-row"><span><b>${escapeHtml(x.description||x.kind||"Операция")}</b><small>${escapeHtml(x.created_at||"")}</small></span><strong class="${cls}">${sign}${amount.toLocaleString("ru-RU")} G</strong></div>`;}).join("");
}
async function loadAdminPanel(){
  const panel=document.getElementById("admin-panel");if(!panel)return;
  try{
    const allowed=await checkAdminAccess(true);if(!allowed){panel.hidden=true;return;}
    panel.hidden=false;
    const data=await api("/api/admin/overview");
    const stats=document.getElementById("admin-stats");
    stats.innerHTML=[["Пользователи",data.users],["Баланс пользователей",`${Number(data.total_balance_g).toLocaleString("ru-RU")} G`],["Зачислено через Stars",`${Number(data.stars_credited_g).toLocaleString("ru-RU")} G`],["Оплачено счетов",data.paid_invoices],["Ожидают оплаты",data.pending_invoices]].map(([a,b])=>`<div class="admin-stat"><small>${a}</small><b>${b}</b></div>`).join("");
  }catch(e){console.warn("Admin panel unavailable",e);}
}
async function searchAdminUsers(){
  const q=document.getElementById("admin-user-query")?.value.trim()||"";
  const root=document.getElementById("admin-users");if(!root)return;
  try{const data=await api(`/api/admin/users?q=${encodeURIComponent(q)}`);root.innerHTML=data.users.length?data.users.map(u=>`<div class="admin-user"><span>${escapeHtml(u.client_id)}<small> · ${u.tx_count} операций</small></span><b>${Number(u.balance).toLocaleString("ru-RU")} G</b></div>`).join(""):"<small>Пользователи не найдены.</small>";}catch(e){root.textContent=e.message;}
}
document.getElementById("admin-user-search")?.addEventListener("click",searchAdminUsers);
document.getElementById("admin-adjust")?.addEventListener("click",async()=>{
  const status=document.getElementById("admin-status");
  const rawId=document.getElementById("admin-target-id")?.value.trim()||"";
  const client_id=rawId.startsWith("tg_")?rawId:`tg_${rawId}`;
  const amount_g=Number(document.getElementById("admin-amount")?.value);
  const reason=document.getElementById("admin-reason")?.value.trim()||"";
  if(!/^tg_[0-9]{5,15}$/.test(client_id)||!Number.isInteger(amount_g)||amount_g===0||reason.length<3){status.textContent="Проверь Telegram ID, сумму и причину.";return;}
  try{const result=await api("/api/admin/balance",{method:"POST",body:JSON.stringify({client_id,amount_g,reason})});status.textContent=`Готово. Новый баланс: ${result.balance} G.`;await loadAdminPanel();await searchAdminUsers();}catch(e){status.textContent=e.message;}
});

async function initializeTelegramAccount(){
  if(!telegramInitData){
    const status=document.getElementById("stars-payment-status");
    if(status)status.textContent="Для пополнения открой Mini App из Telegram-бота.";
    const out=document.getElementById("case-result");
    if(out)out.textContent="Открой приложение через Telegram, чтобы загрузить свой профиль.";
    return;
  }
  try{
    const auth=await api("/api/auth",{method:"POST",body:JSON.stringify({init_data:telegramInitData})});
    clientId=auth.client_id;telegramUser={...auth.user,photo_url:tg?.initDataUnsafe?.user?.photo_url||""};setBalance(auth.balance);
    await refreshDemoState();
    await checkAdminAccess(true);
    updateStarsSummary();
  }catch(error){
    const status=document.getElementById("stars-payment-status");
    if(status)status.textContent=error.message;
    console.error("Telegram authentication failed",error);
  }
}
initializeTelegramAccount();
