const tg = window.Telegram?.WebApp;
if (tg) { tg.ready(); tg.expand(); }

const CASES = {
  warmup:{name:"CS:GO Weapon Case",price:15}, weapon:{name:"eSports 2013 Case",price:60},
  premium:{name:"Operation Bravo Case",price:100}, secret:{name:"CS:GO Weapon Case 2",price:250},
  dragon:{name:"eSports 2013 Winter Case",price:500}, legend:{name:"Winter Offensive Weapon Case",price:1000}
};
const telegramInitData = tg?.initData || "";
let clientId = null;
let telegramUser = null;
let gBalance = 0;
let selectedCase = "";
let selectedCaseCount = 1;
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
  gBalance = Number(v);
  const el=document.getElementById("balance");
  if(el) el.textContent=String(gBalance);
  const profile=document.querySelector(".profile-balance");
  if(profile) profile.textContent=`${gBalance} G`;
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
    const state=await api(`/api/game/state?client_id=${encodeURIComponent(clientId)}`);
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
    loadWalletLedger();
    const shopBalance=document.getElementById("shop-balance-value");
    if(shopBalance)shopBalance.textContent=`${state.balance} G`;
  } catch(e) {
    console.error(e);
    const out=document.getElementById("case-result");
    if(out) out.textContent="Не удалось загрузить профиль. Обнови страницу.";
  }
}
async function loadWalletLedger(){
  const root=document.getElementById("wallet-ledger-list");
  if(!root || !clientId) return;
  root.innerHTML="<small>Загружаем историю…</small>";
  try{
    const data=await api("/api/wallet/ledger?limit=30");
    const rows=data.entries||[];
    if(!rows.length){root.innerHTML='<div class="wallet-ledger-empty">Операций пока нет.</div>';return;}
    root.innerHTML=rows.map(row=>{
      const delta=Number(row.delta_g||0), positive=delta>=0;
      const date=row.created_at?new Date(row.created_at.replace(" ","T")+"Z").toLocaleString("ru-RU",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"}):"";
      const label=({opening_balance:"Начальный баланс",balance_change:"Изменение баланса"})[row.event_type]||"Операция с балансом";
      return `<div class="wallet-ledger-row"><span class="wallet-ledger-icon">${positive?"＋":"−"}</span><span class="wallet-ledger-copy"><b>${label}</b><small>${escapeHtml(date)}</small></span><strong class="${positive?"is-positive":"is-negative"}">${positive?"+":""}${delta.toLocaleString("ru-RU")} G</strong><small class="wallet-ledger-after">Баланс: ${Number(row.balance_after).toLocaleString("ru-RU")} G</small></div>`;
    }).join("");
  }catch(e){root.innerHTML=`<div class="wallet-ledger-empty">${escapeHtml(e.message||"Не удалось загрузить историю")}</div>`;}
}
document.getElementById("wallet-ledger-refresh")?.addEventListener("click",loadWalletLedger);

function renderInventory(items){
  const root=document.getElementById("inventory-list");
  if(!root) return;
  if(!items.length){root.innerHTML="<small>Предметы появятся после открытия кейса.</small>";return;}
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
  if(typeof closeCaseDetails==="function") closeCaseDetails();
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
  if(["tasks","friends","race","giveaways"].includes(name)) loadFeatures();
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

function openCaseDetails(card){
  selectedCase=card.dataset.case;
  if(!CASES[selectedCase]) return;
  document.querySelectorAll(".loot-card").forEach(c=>c.classList.toggle("chosen",c.dataset.case===selectedCase));
  const openButton=document.getElementById("open-case");
  openButton.disabled=false;
  const contents=document.getElementById("case-contents");
  if(contents){
    const preview=catalog.length?catalog.slice(0,12):[{name:"Каталог загружается",value:0,rarity:"CS2"}];
    contents.innerHTML=preview.map(x=>`<div class="case-content-item"><span>${x.image?`<img src="${escapeHtml(x.image)}" alt="" loading="lazy">`:'<b>CS2</b>'}</span><b>${escapeHtml(x.name)}</b><small>${escapeHtml(x.rarity||"CS2")} · ${Number(x.value)} G</small></div>`).join("");
  }
  openButton.textContent=`Открыть ${selectedCaseCount} · ${CASES[selectedCase].price*selectedCaseCount} G`;
  document.getElementById("case-modal-title").textContent=CASES[selectedCase].name;
  document.getElementById("case-result").textContent=`${CASES[selectedCase].name}: стоимость ${CASES[selectedCase].price} G.`;
  document.getElementById("roulette-track").innerHTML='<div class="roulette-placeholder">Готов к открытию</div>';
  document.getElementById("case-modal").hidden=false;
  document.getElementById("case-modal-backdrop").hidden=false;
  document.body.classList.add("case-modal-open");
}
function closeCaseDetails(){
  document.getElementById("case-modal").hidden=true;
  document.getElementById("case-modal-backdrop").hidden=true;
  document.body.classList.remove("case-modal-open");
}
document.querySelectorAll(".loot-card").forEach(card=>card.addEventListener("click",()=>openCaseDetails(card)));
document.getElementById("case-modal-close")?.addEventListener("click",closeCaseDetails);
document.getElementById("case-modal-backdrop")?.addEventListener("click",closeCaseDetails);
document.addEventListener("keydown",event=>{if(event.key==="Escape")closeCaseDetails();});
async function loadRealCaseArtwork(){
  try{
    const data=await api("/api/game/cases");
    const root=document.getElementById("case-grid");if(!root)return;
    const ids=Object.keys(CASES);
    const rows=ids.map(id=>(data.items||[]).find(x=>x.id===id)).filter(Boolean);
    if(!rows.length)return;
    root.innerHTML=ids.map((id,i)=>{
      const crate=rows[i]||{name:CASES[id].name,image:""};
      return `<button class="loot-card" data-case="${id}"><div class="loot-art"><img src="${escapeHtml(crate.image)}" alt="" loading="lazy"></div><b>${escapeHtml(crate.name||CASES[id].name)}</b><small>${CASES[id].price.toLocaleString("ru-RU")} G</small></button>`;
    }).join("");
    root.querySelectorAll(".loot-card").forEach(card=>card.addEventListener("click",()=>openCaseDetails(card)));
  }catch(error){console.warn("CS2 crate images unavailable",error);}
}
loadRealCaseArtwork();
document.querySelectorAll("#case-multipliers [data-count]").forEach(button=>button.addEventListener("click",()=>{
  selectedCaseCount=[1,3,5].includes(Number(button.dataset.count))?Number(button.dataset.count):1;
  document.querySelectorAll("#case-multipliers [data-count]").forEach(x=>x.classList.toggle("selected",x===button));
  const openButton=document.getElementById("open-case");
  if(openButton){openButton.textContent=`Открыть ${selectedCaseCount}${selectedCase?` · ${CASES[selectedCase].price*selectedCaseCount} G`:""}`;}
}));

function makeRouletteTile(item, extraClass=""){
  const image=item.image||item.image_url||"";
  return `<div class="roulette-tile ${extraClass}"><span class="roulette-image">${image?`<img src="${escapeHtml(image)}" alt="" loading="lazy">`:'<b>CS2</b>'}</span><b>${escapeHtml(item.name)}</b><small>${Number(item.value)} G</small></div>`;
}
document.getElementById("open-case").addEventListener("click", async()=>{
  const out=document.getElementById("case-result");
  const button=document.getElementById("open-case");
  if(!selectedCase || opening) return;
  opening=true;button.disabled=true;button.textContent="Открываем…";out.textContent="Сервер рассчитывает результат открытия…";
  try{
    if(![1,3,5].includes(selectedCaseCount))throw new Error("Можно открыть только 1, 3 или 5 кейсов");
    const result=await api("/api/game/open-case",{method:"POST",body:JSON.stringify({client_id:clientId,case_id:selectedCase,count:selectedCaseCount})});
    setBalance(result.balance);
    const prizes=result.prizes||[result.prize];
    const rouletteWindow=document.getElementById("roulette-window");
    const pool=catalog.length?catalog:[];
    // Для ×3/×5 запускается отдельная рулетка на каждый результат;
    // центральный выигрышный предмет каждой дорожки возвращён сервером.
    rouletteWindow.innerHTML=prizes.map((prize,lane)=>{
      const fillers=[];
      for(let i=0;i<24;i++) fillers.push(pool.length?pool[(i*37+11+lane*13)%pool.length]:prize);
      fillers.push(prize);
      for(let i=0;i<4;i++) fillers.push(pool.length?pool[(i*19+7+lane*5)%pool.length]:prize);
      return `<div class="roulette-lane"><div class="roulette-pointer"></div><div class="roulette-track">${fillers.map((item,i)=>makeRouletteTile(item,i===24?"winning-tile":"")).join("")}</div></div>`;
    }).join("");
    const tracks=[...rouletteWindow.querySelectorAll(".roulette-track")];
    tracks.forEach((track,index)=>{window.setTimeout(()=>{track.classList.add("spin");},index*180);});
    await new Promise(resolve=>setTimeout(resolve,4300+Math.max(0,prizes.length-1)*180));
    out.innerHTML=prizes.length===1?`Выпало: <b>${escapeHtml(prizes[0].name)}</b> · ${escapeHtml(prizes[0].rarity)} · <b>${prizes[0].value} G</b>.`:`<b>Открыто ${prizes.length} кейсов · списано ${result.cost} G</b><div class="case-results-grid">${prizes.map(p=>`<div class="case-result-item">${p.image?`<img src="${escapeHtml(p.image)}" alt="">`:""}<b>${escapeHtml(p.name)}</b><small>${escapeHtml(p.rarity)} · ${p.value} G</small></div>`).join("")}</div><small>Предметы добавлены в инвентарь.</small>`;
    await refreshDemoState();
  }catch(e){out.textContent=e.message;}
  finally{opening=false;button.disabled=!selectedCase;button.textContent=`Открыть ${selectedCaseCount} · ${CASES[selectedCase]?.price*selectedCaseCount||0} G`;}
});

async function loadCatalog(){
  try{
    const data=await api("/api/game/catalog");
    catalog=data.items||[];
    renderCatalog();
  }catch(e){document.getElementById("upgrade-catalog").textContent=e.message;}
}
function renderUpgradeInventory(){
  const root=document.getElementById("upgrade-inventory");
  if(!root)return;
  if(!inventory.length){root.innerHTML="<small>Инвентарь пуст. Сначала открой кейс.</small>";return;}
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
  const chance=source&&target?Math.min(70,source.value/target.value*70):null;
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
  const ring=document.getElementById("upgrade-ring");
  if(!selectedInventoryId||!selectedTargetId)return;
  button.disabled=true;msg.textContent="Сервер проверяет шанс и проводит апгрейд…";
  if(ring){ring.classList.remove("rolling");void ring.offsetWidth;ring.classList.add("rolling");}
  try{
    const result=await api("/api/game/upgrade",{method:"POST",body:JSON.stringify({client_id:clientId,inventory_id:selectedInventoryId,target_id:selectedTargetId})});
    await new Promise(resolve=>setTimeout(resolve,1500));
    if(ring)ring.classList.remove("rolling");
    msg.innerHTML=result.won
      ?`<b>УСПЕХ!</b> Получен <b>${escapeHtml(result.target.name)}</b> · шанс ${result.chance}%.`
      :`<b>НЕУДАЧА</b> Исходный предмет потерян · шанс ${result.chance}%.`;
    selectedInventoryId=null;selectedTargetId=null;
    await refreshDemoState();updateUpgradePreview();
  }catch(e){if(ring)ring.classList.remove("rolling");msg.textContent=e.message;}
  finally{button.disabled=!(selectedInventoryId&&selectedTargetId);}
});
loadCatalog();

const board=document.getElementById("mines-board");
function drawBoard(){
  board.innerHTML="";
  for(let i=0;i<25;i++){
    const b=document.createElement("button");
    b.className="mine-cell";b.textContent=mineOpened.has(i)?"◆":"＋";
    if(mineOpened.has(i)){b.classList.add("open");b.innerHTML=`<img class="mine-key-sticker" src="/static/art/stickers/key.svg" alt="Ключ">`;}
    b.disabled=!mineActive||mineOpened.has(i);
    b.addEventListener("click",()=>revealCell(i,b));
    board.appendChild(b);
  }
}
async function revealCell(i,el){
  if(!mineActive||mineOpened.has(i)||!mineGameId)return;
  el.disabled=true;
  try{
    const result=await api("/api/game/mines/reveal",{method:"POST",body:JSON.stringify({client_id:clientId,game_id:mineGameId,cell:i})});
    mineOpened=new Set(result.opened||[]);
    if(result.hit){
      mineActive=false;setBalance(result.balance);
      drawBoard();
      (result.mine_cells||[]).forEach(n=>{const cell=board.children[n];if(cell){cell.classList.add("boom");cell.innerHTML=`<img class="gaben-face-sticker" src="/static/art/stickers/gaben-face.svg" alt="Габен">`;}});
      document.getElementById("mines-message").textContent="Бомба! Ставка потеряна.";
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
  if(bet<=0||bet>gBalance){msg.textContent="Недостаточно G Coin на балансе.";return;}
  const button=document.getElementById("mines-start");button.disabled=true;
  try{
    const result=await api("/api/game/mines/start",{method:"POST",body:JSON.stringify({client_id:clientId,bet,mines})});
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
    const result=await api("/api/game/mines/cashout",{method:"POST",body:JSON.stringify({client_id:clientId,game_id:mineGameId})});
    mineActive=false;setBalance(result.balance);
    document.getElementById("mines-message").textContent=`Забрано ${result.payout} G · множитель x${Number(result.multiplier).toFixed(2)}.`;
    document.getElementById("mines-start").disabled=false;drawBoard();
  }catch(e){document.getElementById("mines-message").textContent=e.message;button.disabled=false;}
});
document.getElementById("random-btn").addEventListener("click",async()=>{
  const button=document.getElementById("random-btn"), result=document.getElementById("random-result");
  const bet=Math.floor(Number(document.getElementById("random-bet")?.value)||0);
  if(!clientId){result.textContent="Сначала открой приложение через Telegram.";return;}
  if(bet<1||bet>100000||bet>gBalance){result.textContent="Проверь ставку и баланс.";return;}
  button.disabled=true;button.textContent="Определяем результат…";
  try{
    const data=await api("/api/game/random/play",{method:"POST",body:JSON.stringify({client_id:clientId,bet})});
    setBalance(data.balance);
    document.getElementById("random-copy").textContent=data.won?"ПОБЕДА! Карта открыта.":"В этот раз без выигрыша. Попробуй снова.";
    result.textContent=data.won?`Выигрыш ${data.payout} G · x2`:`Ставка ${data.bet} G проиграла.`;
    await refreshDemoState();
  }catch(e){result.textContent=e.message;}
  finally{button.disabled=false;button.textContent="Испытать удачу";}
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
    return `<div class="steam-game-row"><img class="steam-game-thumb" src="${escapeHtml(game.image||game.header_image||'')}" alt="" loading="lazy" onerror="this.style.visibility='hidden'"><div class="steam-game-main"><b>${escapeHtml(game.name)}</b><span>${escapeHtml(priceLabel)} · справочная цена</span></div><a class="steam-buy-btn" href="${escapeHtml(game.steam_url||`https://store.steampowered.com/app/${Number(game.app_id)}/`)}" target="_blank" rel="noopener">В Steam ↗</a></div>`;
  }).join("");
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
    const result=await api('/api/game/steam/purchase',{method:'POST',body:JSON.stringify({client_id:clientId,app_id:appId})});
    setBalance(result.balance);
    steamStatus.textContent=`${result.game.name} добавлена в инвентарь за ${result.charged_g} G.`;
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
  if(starsSummary)starsSummary.innerHTML=valid?`К зачислению без промокода: <b>${formatInt(credit)} G</b>`:"Укажи количество от 1 до 10 000 ⭐";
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
    if(!document.getElementById("admin-section-nav")){
      const nav=document.createElement("div");nav.id="admin-section-nav";nav.className="admin-section-nav";
      const cards=[...panel.querySelectorAll(":scope > .panel")];
      const names=["Операции","Пользователи","Баланс","Промокод","Гонка","Создать розыгрыш","Каталог CS2","Призы гонки","Ежедневный кейс","Задания","Промокоды","Антифрод","Розыгрыши"];
      cards.forEach((card,i)=>{card.dataset.adminSection=String(i);card.hidden=i!==0;});
      const sectionCount=Math.min(names.length,cards.length);
      nav.innerHTML=names.slice(0,sectionCount).map((n,i)=>`<button type="button" data-admin-section="${i}" class="${i===0?"active":""}">${n}</button>`).join("");
      panel.insertBefore(nav,panel.querySelector(".admin-stats").nextSibling);
      const activateAdminSection=(index)=>{
        nav.querySelectorAll("button").forEach(x=>x.classList.toggle("active",x===nav.querySelector(`[data-admin-section="${index}"]`)));
        cards.forEach((card,i)=>card.hidden=i!==index);
        try{sessionStorage.setItem("pg_admin_section",String(index));}catch(_){}
      };
      nav.querySelectorAll("button").forEach(btn=>btn.addEventListener("click",()=>activateAdminSection(Number(btn.dataset.adminSection))));
      let initialSection=0;try{initialSection=Math.min(sectionCount-1,Math.max(0,Number(sessionStorage.getItem("pg_admin_section")||0)));}catch(_){}
      activateAdminSection(initialSection);
    }
    const data=await api("/api/admin/overview");
    const stats=document.getElementById("admin-stats");
    const recent=document.getElementById("admin-recent-transactions");if(recent)recent.innerHTML=(data.recent_transactions||[]).map(t=>`<div class="admin-list-row"><span><b>${escapeHtml(t.client_id)} · ${Number(t.amount_g)>0?"+":""}${t.amount_g} G</b><small>${escapeHtml(t.kind)} · ${escapeHtml(t.description)} · ${escapeHtml(t.created_at)}</small></span></div>`).join("")||"<small>Операций пока нет.</small>";
    stats.innerHTML=[["Пользователи",data.users],["Баланс игроков",`${Number(data.total_balance_g).toLocaleString("ru-RU")} G`],["Зачислено Stars",`${Number(data.stars_credited_g).toLocaleString("ru-RU")} G`],["Оплачено счетов",data.paid_invoices],["Ожидают оплаты",data.pending_invoices],["Открытия кейсов",data.openings],["Раунды минёра",data.mines_rounds],["Розыгрыши",data.giveaways],["Промокоды",data.promocodes],["Антифрод-события",data.antifraud_open],["Ограниченные аккаунты",data.blocked_users]].map(([a,b])=>`<div class="admin-stat"><small>${a}</small><b>${b}</b></div>`).join("");
    await loadAdminControlCenter();
  }catch(e){console.warn("Admin panel unavailable",e);}
}
async function searchAdminUsers(){
  const q=document.getElementById("admin-user-query")?.value.trim()||"";
  const root=document.getElementById("admin-users");if(!root)return;
  try{const data=await api(`/api/admin/users?q=${encodeURIComponent(q)}`);root.innerHTML=data.users.length?data.users.map(u=>`<div class="admin-user"><span>${escapeHtml(u.client_id)}<small> · ${u.tx_count} операций · ${u.status||"active"}</small></span><b>${Number(u.balance).toLocaleString("ru-RU")} G</b><button class="secondary-btn" data-user-block="${escapeHtml(u.client_id)}" data-blocked="${u.status==="blocked"?"1":"0"}">${u.status==="blocked"?"Разблокировать":"Ограничить"}</button></div>`).join(""):"<small>Пользователи не найдены.</small>";
    root.querySelectorAll("[data-user-block]").forEach(btn=>btn.addEventListener("click",async()=>{const blocked=btn.dataset.blocked!=="1";if(!confirm(blocked?"Ограничить доступ этому аккаунту?":"Снять ограничение с аккаунта?"))return;try{await api(`/api/admin/users/${encodeURIComponent(btn.dataset.userBlock)}/status`,{method:"POST",body:JSON.stringify({blocked})});await searchAdminUsers();}catch(e){alert(e.message);}}));}catch(e){root.textContent=e.message;}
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
let adminControlCache=null;
async function loadAdminControlCenter(){
  const d=await api("/api/admin/control-center");adminControlCache=d;
  const settings=d.settings||{};
  const enabled=document.getElementById("free-case-enabled");if(enabled)enabled.checked=settings.free_case_enabled!=="0";
  const reward=document.getElementById("free-case-reward");if(reward)reward.value=settings.free_case_reward||10;
  const cooldown=document.getElementById("free-case-cooldown");if(cooldown)cooldown.value=settings.free_case_cooldown_hours||24;
  const raceList=document.getElementById("race-prize-list");if(raceList)raceList.innerHTML=(d.race_prizes||[]).map(x=>`<div class="admin-list-row"><span><b>${x.place} место</b><small>${escapeHtml(x.item_name||"Предмет не выбран")} · ${x.reward_g||0} G</small></span></div>`).join("")||"<small>Призы ещё не настроены.</small>";
  const taskList=document.getElementById("task-admin-list");if(taskList)taskList.innerHTML=(d.tasks||[]).map(t=>`<div class="admin-list-row"><span><b>${escapeHtml(t.title)}</b><small>${escapeHtml(t.task_id)} · цель ${t.goal} · ${t.reward_g} G</small></span><button class="secondary-btn" data-task-toggle="${escapeHtml(t.task_id)}" data-active="${t.active?1:0}">${t.active?"Отключить":"Включить"}</button></div>`).join("");
  taskList?.querySelectorAll("[data-task-toggle]").forEach(btn=>btn.addEventListener("click",async()=>{try{await api(`/api/admin/tasks/${encodeURIComponent(btn.dataset.taskToggle)}/toggle`,{method:"POST",body:JSON.stringify({active:btn.dataset.active!=="1"})});await loadAdminControlCenter();}catch(e){alert(e.message);}}));
  const promoList=document.getElementById("promo-admin-list");if(promoList)promoList.innerHTML=(d.promos||[]).map(x=>`<div class="admin-list-row"><span><b>${escapeHtml(x.code)} · +${x.percent}%</b><small>${x.uses}/${x.max_uses||"∞"} использований</small></span><button class="secondary-btn" data-promo-toggle="${escapeHtml(x.code)}" data-active="${x.active?1:0}">${x.active?"Выключить":"Включить"}</button></div>`).join("")||"<small>Промокодов пока нет.</small>";
  promoList?.querySelectorAll("[data-promo-toggle]").forEach(btn=>btn.addEventListener("click",async()=>{try{await api(`/api/admin/promocodes/${encodeURIComponent(btn.dataset.promoToggle)}/toggle`,{method:"POST",body:JSON.stringify({active:btn.dataset.active!=="1"})});await loadAdminControlCenter();}catch(e){alert(e.message);}}));
  const riskList=document.getElementById("antifraud-admin-list");if(riskList)riskList.innerHTML=(d.antifraud||[]).filter(x=>x.status==="open").map(x=>`<div class="admin-list-row"><span><b>${escapeHtml(x.severity.toUpperCase())} · ${escapeHtml(x.event_type)}</b><small>${escapeHtml(x.client_id)} · ${escapeHtml(x.details)} · ${escapeHtml(x.created_at)}</small></span><button class="secondary-btn" data-risk-resolve="${x.id}">Закрыть</button></div>`).join("")||"<small>Открытых событий нет.</small>";
  riskList?.querySelectorAll("[data-risk-resolve]").forEach(btn=>btn.addEventListener("click",async()=>{try{await api(`/api/admin/antifraud/${btn.dataset.riskResolve}/resolve`,{method:"POST",body:JSON.stringify({resolved:true})});await loadAdminControlCenter();}catch(e){alert(e.message);}}));
  const giveawayList=document.getElementById("giveaway-admin-list");if(giveawayList)giveawayList.innerHTML=(d.giveaways||[]).map(x=>`<div class="admin-list-row"><span><b>#${x.id} ${escapeHtml(x.title)}</b><small>${escapeHtml(x.prize)} · ${x.participants} участников · ${escapeHtml(x.status)}</small></span></div>`).join("")||"<small>Розыгрышей пока нет.</small>";
}
async function searchAdminSkins(){
  const q=document.getElementById("admin-skin-search")?.value.trim()||"";const root=document.getElementById("admin-skin-results");if(!root)return;
  root.innerHTML="<small>Загружаю каталог CS2…</small>";
  try{const d=await api(`/api/admin/skin-catalog?q=${encodeURIComponent(q)}&limit=100`);root.innerHTML=(d.items||[]).map(x=>`<button class="admin-skin-card" type="button" data-skin-name="${escapeHtml(x.name)}" data-skin-image="${escapeHtml(x.image)}"><img src="${escapeHtml(x.image)}" loading="lazy" alt=""><span><b>${escapeHtml(x.name)}</b><small>${escapeHtml(x.rarity)}</small></span></button>`).join("")||"<small>Ничего не найдено.</small>";
    root.querySelectorAll("[data-skin-name]").forEach(btn=>btn.addEventListener("click",()=>{const name=btn.dataset.skinName,image=btn.dataset.skinImage;const preview=document.getElementById("race-prize-selected");if(preview)preview.innerHTML=`<img src="${escapeHtml(image)}" alt=""><span>${escapeHtml(name)}</span>`;document.getElementById("race-prize-name").value=name;document.getElementById("race-prize-image").value=image;const giveaway=document.getElementById("giveaway-prize-create");if(giveaway)giveaway.value=name;}));
  }catch(e){root.textContent=e.message;}
}
document.getElementById("admin-skin-search-btn")?.addEventListener("click",searchAdminSkins);
document.getElementById("admin-skin-search")?.addEventListener("keydown",e=>{if(e.key==="Enter")searchAdminSkins();});
document.getElementById("race-prize-save")?.addEventListener("click",async()=>{const status=document.getElementById("race-prize-status");try{const place=Number(document.getElementById("race-prize-place").value);const item_name=document.getElementById("race-prize-name").value;const image_url=document.getElementById("race-prize-image").value;if(!item_name)throw new Error("Сначала выбери скин из каталога CS2.");await api("/api/admin/race/prizes",{method:"POST",body:JSON.stringify({prizes:[{place,item_name,image_url,reward_g:Number(document.getElementById("race-prize-g").value||0)}]})});status.textContent=`Приз для ${place} места сохранён.`;await loadAdminControlCenter();}catch(e){status.textContent=e.message;}});
document.getElementById("free-case-save")?.addEventListener("click",async()=>{const status=document.getElementById("free-case-status");try{const r=await api("/api/admin/free-case",{method:"POST",body:JSON.stringify({enabled:document.getElementById("free-case-enabled").checked,reward_g:Number(document.getElementById("free-case-reward").value),cooldown_hours:Number(document.getElementById("free-case-cooldown").value)})});status.textContent=`Настройки сохранены. Награда ${r.reward_g} G.`;await loadAdminControlCenter();}catch(e){status.textContent=e.message;}});
document.getElementById("task-save")?.addEventListener("click",async()=>{const status=document.getElementById("task-admin-status");try{const r=await api("/api/admin/tasks",{method:"POST",body:JSON.stringify({task_id:document.getElementById("task-id-create").value,title:document.getElementById("task-title-create").value,description:document.getElementById("task-desc-create").value,kind:document.getElementById("task-kind-create").value,target_chat:document.getElementById("task-target-chat")?.value||"",goal:Number(document.getElementById("task-goal-create").value),reward_g:Number(document.getElementById("task-reward-create").value)})});status.textContent=`Задание ${r.task_id} сохранено.`;await loadAdminControlCenter();}catch(e){status.textContent=e.message;}});

document.getElementById("promo-create")?.addEventListener("click",async()=>{
  const status=document.getElementById("promo-status");
  try{const result=await api("/api/admin/promocodes",{method:"POST",body:JSON.stringify({code:document.getElementById("promo-code-create").value,percent:Number(document.getElementById("promo-percent-create").value),max_uses:Number(document.getElementById("promo-limit-create").value)})});status.textContent=`Создан ${result.code}: +${result.percent}% к пополнению.`;}catch(e){status.textContent=e.message;}
});
document.getElementById("giveaway-create")?.addEventListener("click",async()=>{
  const status=document.getElementById("giveaway-admin-status");
  try{const result=await api("/api/admin/giveaways",{method:"POST",body:JSON.stringify({title:document.getElementById("giveaway-title-create").value,prize:document.getElementById("giveaway-prize-create").value,prize_image:document.getElementById("race-prize-image")?.value||"",description:document.getElementById("giveaway-description-create").value,ends_at:document.getElementById("giveaway-ends-create").value})});status.textContent=`Розыгрыш #${result.id} опубликован.`;await loadFeatures();}catch(e){status.textContent=e.message;}
});
document.getElementById("race-settle-admin")?.addEventListener("click",async()=>{const status=document.getElementById("race-settle-status");if(!confirm("Начислить награды топ-10 за текущий месяц? Отменить операцию будет нельзя."))return;try{const r=await api("/api/admin/race/settle",{method:"POST"});status.textContent=`Начислено наград: ${r.awards.length}. Сезон ${r.season}.`;await loadAdminPanel();}catch(e){status.textContent=e.message;}});


let featureOverview=null;
async function loadFeatures(){
  if(!clientId)return;
  try{
    featureOverview=await api("/api/features/overview");
    const rank=document.getElementById("profile-rank");if(rank)rank.textContent=featureOverview.profile?.rank||"НОВИЧОК";
    const ps=document.getElementById("profile-stats"), st=featureOverview.profile||{};if(ps)ps.innerHTML=`<span>Открытия <b>${st.openings||0}</b></span><span>Минёр <b>${st.mines||0}</b></span><span>Друзья <b>${st.referrals||0}</b></span>`;
    const d=featureOverview.daily||{};
    const streak=document.getElementById("daily-streak");if(streak)streak.textContent=`Серия входов: ${d.streak||0} дней`;
    const rewards=document.getElementById("daily-rewards");
    if(rewards)rewards.innerHTML=(d.rewards||[]).map((v,i)=>`<div class="daily-day ${i<(d.streak||0)?"done":""} ${i===(d.streak||0)&&!d.claimed_today?"active":""}"><b>Д${i+1}</b><small>+${v} G</small></div>`).join("");
    const dailyBtn=document.getElementById("daily-claim");if(dailyBtn){const rem=Number(d.cooldown_remaining||0);dailyBtn.disabled=!!d.claimed_today||d.enabled===false||rem>0;dailyBtn.textContent=d.enabled===false?"Бесплатная награда отключена":d.claimed_today?"Награда получена сегодня":rem>0?`Доступно через ${Math.floor(rem/3600)} ч. ${Math.floor((rem%3600)/60)} мин.`:`Забрать ${d.next_reward||10} G`;}
    const taskRoot=document.getElementById("task-list");
    if(taskRoot)taskRoot.innerHTML=(featureOverview.tasks||[]).map(t=>`<div class="feature-card task-card"><div><b>${escapeHtml(t.title)}</b><p>${escapeHtml(t.description)}</p>${(["subscription","giveaway"].includes(t.kind)&&t.target_chat)?`<small class="task-channel">${t.kind==="subscription"?"Канал":"ID розыгрыша"}: ${escapeHtml(t.target_chat)}</small>`:""}<div class="task-progress"><i style="width:${Math.min(100,100*t.progress/t.goal)}%"></i></div><small>${t.progress}/${t.goal}</small></div><div class="task-reward">+${t.reward} G</div>${t.claimed?'<button class="secondary-btn" disabled>Получено</button>':t.completed?`<button class="primary-btn" data-task-claim="${escapeHtml(t.id)}">Забрать</button>`:(["subscription","giveaway"].includes(t.kind))?`<button class="secondary-btn" data-task-check>Проверить</button>`:'<button class="secondary-btn" disabled>Выполняется</button>'}</div>`).join("")||'<div class="empty-state">Пока нет доступных заданий.</div>';
    taskRoot?.querySelectorAll("[data-task-claim]").forEach(btn=>btn.addEventListener("click",async()=>{btn.disabled=true;try{const r=await api("/api/tasks/claim",{method:"POST",body:JSON.stringify({client_id:clientId,task_id:btn.dataset.taskClaim})});setBalance(r.balance);await loadFeatures();await refreshDemoState();}catch(e){btn.disabled=false;alert(e.message);}}));
    taskRoot?.querySelectorAll("[data-task-check]").forEach(btn=>btn.addEventListener("click",async()=>{btn.disabled=true;btn.textContent="Проверяем…";await loadFeatures();}));
    const link=featureOverview.referrals?.link||"";
    [document.getElementById("race-ref-link"),document.getElementById("friends-link")].forEach(el=>{if(el)el.textContent=link.includes("YOUR_BOT")?"Укажи BOT_USERNAME в Railway Variables, чтобы сформировать ссылку приглашения.":link;});
    const count=featureOverview.referrals?.count||0;const fc=document.getElementById("friends-count");if(fc)fc.textContent=`${count} приглашённых`;
    const lb=document.getElementById("race-leaderboard");
    if(lb){const rows=featureOverview.leaderboard||[];const prizeMap=new Map((featureOverview.race_prizes||[]).map(x=>[Number(x.place),x]));lb.innerHTML='<div><b>#</b><b>Участник</b><b>Приглашено</b><b>Приз</b></div>'+ (rows.length?rows.map((r,i)=>{const p=prizeMap.get(i+1);const prize=p?.item_name?escapeHtml(p.item_name):(p?.reward_g?`${p.reward_g} G`:`${[500,300,150,100,75,50,40,30,20,10][i]||0} G`);return `<div><span>${i+1}</span><span>${escapeHtml(String(r.referrer_id).replace(/^tg_(\d{2})\d+(\d{2})$/,"$1••••$2"))}</span><span>${r.invites}</span><span>${prize}</span></div>`;}).join(""):'<div class="empty-state">Пока нет приглашённых игроков.</div>');}
    const giveaways=document.getElementById("giveaway-list");
    if(giveaways){const rows=featureOverview.giveaways||[];giveaways.innerHTML=rows.length?rows.map(g=>`<div class="feature-card"><b>${escapeHtml(g.title)}</b><p>${escapeHtml(g.description||"")}</p><div class="task-reward">${g.prize_image?`<img src="${escapeHtml(g.prize_image)}" alt="" style="width:58px;height:42px;object-fit:contain;vertical-align:middle">`:""} Приз: ${escapeHtml(g.prize)}</div><small>Участников: ${g.participants} · до ${escapeHtml(g.ends_at)}</small><button class="${g.joined?"secondary-btn":"primary-btn"}" data-giveaway="${g.id}" ${g.joined?"disabled":""}>${g.joined?"Ты участвуешь":"Участвовать"}</button>${adminAccess?`<button class="secondary-btn" data-draw-giveaway="${g.id}">Выбрать победителя</button>`:""}</div>`).join(""):'<div class="empty-state"><b>Активных розыгрышей пока нет</b><small>Новые события появятся после публикации администратором.</small></div>';}
    giveaways?.querySelectorAll("[data-giveaway]").forEach(btn=>btn.addEventListener("click",async()=>{btn.disabled=true;try{await api(`/api/giveaways/${btn.dataset.giveaway}/join`,{method:"POST"});await loadFeatures();}catch(e){btn.disabled=false;alert(e.message);}}));
    giveaways?.querySelectorAll("[data-draw-giveaway]").forEach(btn=>btn.addEventListener("click",async()=>{if(!confirm("Выбрать случайного победителя?"))return;btn.disabled=true;try{const r=await api(`/api/admin/giveaways/${btn.dataset.drawGiveaway}/draw`,{method:"POST"});alert(`Победитель: ${r.winner}. Приз: ${r.prize}. Выдачу необходимо подтвердить вручную.`);await loadFeatures();}catch(e){btn.disabled=false;alert(e.message);}}));
  }catch(e){console.warn("Feature data unavailable",e);}
}
async function copyReferral(){const value=featureOverview?.referrals?.link||"";if(!value||value.includes("YOUR_BOT")){alert("Администратору нужно указать BOT_USERNAME в переменных Railway.");return;}try{await navigator.clipboard.writeText(value);alert("Реферальная ссылка скопирована!");}catch(_){tg?.showPopup?.({message:value});}}
document.getElementById("copy-ref-link")?.addEventListener("click",copyReferral);
document.getElementById("friends-copy")?.addEventListener("click",copyReferral);
document.getElementById("friends-share")?.addEventListener("click",()=>{const value=featureOverview?.referrals?.link||"";if(!value||value.includes("YOUR_BOT")){alert("Ссылка появится после настройки BOT_USERNAME.");return;}const shareUrl=`https://t.me/share/url?url=${encodeURIComponent(value)}&text=${encodeURIComponent("Залетай в Пухлого Габена!")}`;if(tg?.openTelegramLink)tg.openTelegramLink(shareUrl);else window.open(shareUrl,"_blank","noopener,noreferrer");});
document.getElementById("daily-claim")?.addEventListener("click",async()=>{const btn=document.getElementById("daily-claim"),status=document.getElementById("daily-status");btn.disabled=true;try{const r=await api("/api/daily/claim",{method:"POST"});setBalance(r.balance);status.textContent=`Получено ${r.reward} G · серия ${r.streak} дней`;await loadFeatures();await refreshDemoState();}catch(e){status.textContent=e.message;btn.disabled=false;}});

async function initializeTelegramAccount(){
  if(!telegramInitData){
    const status=document.getElementById("stars-payment-status");
    if(status)status.textContent="Для пополнения открой Mini App из Telegram-бота.";
    const out=document.getElementById("case-result");
    if(out)out.textContent="Открой приложение через Telegram, чтобы загрузить свой профиль.";
    return;
  }
  try{
    const auth=await api("/api/auth",{method:"POST",body:JSON.stringify({init_data:telegramInitData,start_param:tg?.initDataUnsafe?.start_param||""})});
    clientId=auth.client_id;telegramUser={...auth.user,photo_url:tg?.initDataUnsafe?.user?.photo_url||""};setBalance(auth.balance);
    await refreshDemoState();
    await loadFeatures();
    await checkAdminAccess(true);
    updateStarsSummary();
  }catch(error){
    const status=document.getElementById("stars-payment-status");
    if(status)status.textContent=error.message;
    console.error("Telegram authentication failed",error);
  }
}
initializeTelegramAccount();
