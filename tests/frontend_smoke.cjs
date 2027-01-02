// Local UI regression test. All Telegram and API traffic is intercepted by fixtures.
// Run: node tests/frontend_smoke.cjs (requires Playwright and Chromium).
const {chromium}=require('playwright'), fs=require('fs'), assert=require('node:assert/strict');
const html=fs.readFileSync(require('path').join(__dirname,'../frontend/index.html'),'utf8');
const id='11111111-1111-4111-8111-111111111111',other='22222222-2222-4222-8222-222222222222';
const variant='33333333-3333-4333-8333-333333333333',pid='44444444-4444-4444-8444-444444444444';
const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jTEsAAAAASUVORK5CYII=','base64');
const testUrl='https://aura-ui.test/';
async function setup(browser,width,height,guest=false,walletEnabled=false,photoInitial=1,betaScenario=false,initialLanguage="ru",extraAssets=[],initialShare="",production=false,commerce={}){
 const ctx=await browser.newContext({viewport:{width,height},isMobile:true,hasTouch:true,deviceScaleFactor:1});
 const page=await ctx.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
 let invited=false,accepted=false,applied=false,full=false,language=initialLanguage,creatorSubmissions=[];
 const checklistItems=[{id:'access',group:'1. Вход и интерфейс',title:'Вход и приглашение',instruction:'Откройте бота.'},{id:'tabs',group:'1. Вход и интерфейс',title:'Навигация',instruction:'Откройте вкладки.'},{id:'ai_text',group:'2. Студия',title:'AI по тексту',instruction:'При наличии квоты.'}];
 const checklistStates={};
 const checklistSnapshot=()=>{const items=checklistItems.map(x=>({...x,result:checklistStates[x.id]||'todo'}));const counts=Object.fromEntries(['todo','passed','issue','blocked'].map(k=>[k,items.filter(x=>x.result===k).length]));return {version:'beta-checklist-v1',items,counts,total:items.length,checked:counts.passed+counts.issue,self_reported:true};};

 let free=1,photo=photoInitial,betaActive=false,packs=[],assets=[{asset_id:id,prompt:'Тестовый стикер',preset_code:'cute_pet',is_watermarked:false,work_key:'AURA-'+id.toUpperCase()},...extraAssets];
 let calls=[],postCalls=[],externalCalls=[],agentLeft=4,engineCalls=[],creativeDrafts=[],fraudScanned=false,fraudReviewed=false;
 const wallet={balance:5000,hd:0,pass_expires:0,listings:[],unlocked:[],receipts:[],price_tiers:[[0,29],[10,39],[50,49],[150,69],[500,99]],products:{bundle_5_hd:{price:149,title:'5 HD-кредитов'},pack_15_hd:{price:399,title:'15 HD-кредитов'},creator_pass_7d:{price:49,title:'Creator Pass'}}};
 const moderationItems=[
  {submission_id:variant,title:'BOT спорная работа',category:'animals',status:'pending',mine:false,work_key:'AURA-'+variant.toUpperCase(),author_name:'BOT автор заявки',author_key:variant,technical_status:'review',technical_reasons:['similar_work','prior_registry_match'],matches:[{submission_id:other,title:'BOT совпавшая работа',work_key:'AURA-'+other.toUpperCase(),author_key:other,distance:2,status:'approved'}]},
  {submission_id:pid,title:'BOT заблокированная работа',category:'animals',status:'pending',mine:false,author_name:'BOT автор',technical_status:'blocked',technical_reasons:['registry_mismatch'],matches:[]},
  {submission_id:id,title:'BOT моя работа',category:'animals',status:'pending',mine:true,technical_status:'clear',technical_reasons:[],matches:[]}
 ];
 const items=[{submission_id:other,creator_key:id,author_name:'Автор',title:'Тестовый стикер',category:'animals',price_xtr:29,favorites:1,favorite:false,likes:0,liked:false,mine:false,purchased:false,sale_eligible:commerce.saleEligible??true,following:false,reposted:false,reposts:0}];
 let profileLiked=false;
 await ctx.route('**/*',async route=>{
  let url=new URL(route.request().url());const headers={'access-control-allow-origin':'*','access-control-allow-headers':'authorization,content-type','access-control-allow-methods':'GET,POST,OPTIONS'};
  if(url.hostname==='aura-ui.test'&&!url.pathname.startsWith('/api/'))return route.fulfill({contentType:'text/html',body:production?html.replace('data-aura-environment="staging"','data-aura-environment="production"'):html});
  if(url.hostname==='telegram.org')return route.fulfill({contentType:'application/javascript',body:guest?'window.Telegram={WebApp:{ready(){},expand(){}}}':'window.Telegram={WebApp:{initData:"test-only",initDataUnsafe:{user:{id:12345}},ready(){},expand(){window.__qaExpand=(window.__qaExpand||0)+1},close(){window.__qaClose=(window.__qaClose||0)+1},disableVerticalSwipes(){},enableVerticalSwipes(){},openTelegramLink(url){(window.__qaTelegramLinks??=[]).push(url)}}}'});
  if(url.hostname!=='aura-ui.test'){externalCalls.push(url.hostname);return route.abort();}
  if(route.request().method()==='OPTIONS')return route.fulfill({status:204,headers});
  calls.push(url.pathname);if(route.request().method()==='POST')postCalls.push(url.pathname);
  let result={};
  if(url.pathname==='/api/auth/session')result={access_token:'fixture-token'};
  else if(url.pathname==='/api/beta/status')result={required:betaScenario,eligible:!betaScenario||(invited&&accepted),invited,accepted,applied,recruitment_full:full,language,available:true,version:'beta-2027-01-01-v1'};
  else if(url.pathname==='/api/preferences/language'){const d=route.request().postDataJSON();assert(['ru','uk','en'].includes(d.language));language=d.language;result={language};}
  else if(url.pathname==='/api/beta/checklist'||url.pathname==='/api/admin/beta/checklist/34567'){if(route.request().method()==='POST'){assert.equal(url.pathname,'/api/beta/checklist');const d=route.request().postDataJSON();assert.equal(d.version,'beta-checklist-v1');assert(checklistItems.some(x=>x.id===d.task_id));checklistStates[d.task_id]=d.result;}result=checklistSnapshot();}
  else if(url.pathname==='/api/beta/policy')result={version:'beta-2027-01-01-v1',terms:['Участие бесплатно.'],privacy:['Тестовая политика приватности.'],refunds:['Тестовые операции без денег.']};
  else if(url.pathname==='/api/beta/apply'){const d=route.request().postDataJSON();assert.deepEqual(d,{version:'beta-2027-01-01-v1',platform:'android',adult:true,privacy_acknowledged:true});applied=true;full=true;result={applied:true,created:true};}
  else if(url.pathname==='/api/admin/beta/applications')result={items:[{telegram_id:34567,username:'BOT_volunteer',platform:'android',active:false,created_at:'2027-01-01T12:00:00Z'}]};
  else if(url.pathname==='/api/beta/accept'){const d=route.request().postDataJSON();assert.deepEqual(d,{version:'beta-2027-01-01-v1',terms:true,privacy_acknowledged:true,adult:true});accepted=true;result={eligible:true};}
  else if(url.pathname==='/api/me')result={user:{telegram_id:12345,creator_key:id,username:'test',clean_credits:1,free_quota_left:free,photo_quota_left:photo,is_frozen:false,is_admin:true},features:{generation:true,generation_available:true,image_engines:["flux_schnell","flux_klein"],photo_edit:true,photo_edit_available:true,character:true,payments:false,send_sticker:true,pack_publish:true,webp_export:true,video_export:true,test_wallet:walletEnabled,test_wallet_balance:walletEnabled?wallet.balance:null,beta_testing:true,beta_management:true,creative_orders:true,antifraud:true}};
  else if(url.pathname==='/api/assets')result={assets};
  else if(url.pathname==='/api/studio/agents')result={enabled:true,model:'Granite 4.0 Micro · Cloudflare',agents:[{id:'idea',title:'Генератор идей',description:'Идея'},{id:'prompt',title:'Промпт-мастер',description:'Описание'}],personal_limit:4,personal_left:agentLeft,daily_left:12,total_left:120};
  else if(url.pathname==='/api/studio/agents/run'){const d=route.request().postDataJSON();assert.equal(d.agent,'prompt');assert.equal(d.consent,true);assert(d.request_id);agentLeft--;result={output:'Кот в космосе',personal_left:agentLeft,daily_left:11,total_left:119};}
  else if(url.pathname==='/api/billing/ai-plans')result={payments_enabled:false,daily_limit:10,products:{
    ai_pack_10:{title:'10 AI',price:49,units:10,days:90,hd:0,kind:'pack',status:'disabled'},
    ai_pack_30:{title:'30 AI',price:129,units:30,days:90,hd:0,kind:'pack',status:'disabled'},
    ai_pack_50:{title:'50 AI',price:199,units:50,days:90,hd:0,kind:'pack',status:'disabled'},
    sub_vip_monthly:{title:'Aura VIP',price:849,units:60,days:30,hd:45,kind:'vip',status:'disabled'}}};
  else if(url.pathname==='/api/test-wallet')result=wallet;
  else if(url.pathname==='/api/test-wallet/purchase'){const d=route.request().postDataJSON();assert.equal(d.product_code,'market_sticker_49');assert(d.request_id);if(d.listing_id){assert.equal(d.listing_id,other);assert.equal(d.expected_price_xtr,29);assert(!wallet.listings.includes(other));wallet.listings.push(other);wallet.balance-=29;wallet.receipts.push({title:'Покупка стикера',listing_title:'Тестовый стикер',listing_id:other,product_code:d.product_code,request_id:d.request_id,amount:29,balance:wallet.balance,created_at:1767000000});}else{assert.equal(d.demo_sales,500);assert.equal(d.expected_price_xtr,99);wallet.balance-=99;wallet.receipts.push({title:'Покупка стикера',amount:99,balance:wallet.balance,created_at:1767000000,split:{platform_cents:2970,author_cents:5940,referral_cents:0,reserve_cents:990}});}result=wallet;}
  else if(url.pathname==='/api/admin/users')result={items:[{telegram_id:34567,username:'beta_tester',open_reports:0,protected:false,is_frozen:false}]};
  else if(url.pathname==='/api/admin/testers/34567'){if(route.request().method()==='POST')betaActive=route.request().postDataJSON().action==='grant';result={active:betaActive,expires_at:betaActive?1799000000:0,initial_balance:3000,max_active:10};}
  else if(url.pathname==='/api/admin/launch-readiness')result={version:'2.35.0-staging',counts:{attempts_7d:10,completed_7d:8,moderation_pending:3,published:4,reports_open:0,support_open:1,checkout_pending:0,checkout_stale:0,pending_stale:1,pending_without_link:1,charge_conflicts:0,payment_exceptions:0,risk_pending:0},flags:{generation_configured:true,beta_sandbox:true,payments_enabled:false,market_payments_enabled:false,ai_sales_enabled:false},capacity:{total_cap:30,total_left:20,free_daily_cap:5,free_daily_left:3,paid_daily_cap:15,paid_daily_left:15,outstanding_ai:0,storage_remaining_bytes:104857600,storage_cap_bytes:157286400}};
  else if(url.pathname==='/api/admin/payment-reconciliation')result={kind:url.searchParams.get('kind'),read_only:true,manual_reconciliation_required:true,has_more:false,items:url.searchParams.get('kind')==='checkout'?[{order_id:id,product_code:'bundle_5_hd',amount_xtr:149,created_at:'2026-12-31T10:00:00Z',checkout_at:'2026-12-31T11:00:00Z'}]:url.searchParams.get('kind')==='pending'?[{order_id:other,product_code:'bundle_5_hd',amount_xtr:149,created_at:'2026-12-31T10:00:00Z',invoice_ready:false}]:[]};
  else if(url.pathname==='/api/creative-requests'){
    if(route.request().method()==='POST'){const d=route.request().postDataJSON();assert.equal(d.rights_confirmed,true);creativeDrafts.push({request_id:pid,...d,status:'pending',mine:true});result={request_id:pid,status:'pending'};}
    else result={items:url.searchParams.get('scope')==='mine'?creativeDrafts:[{request_id:other,title:'BOT пример заявки',brief:'Тестовый творческий бриф',kind:'sticker',status:'open',mine:false,offered:!!creativeDrafts.offered}],has_more:false,payments_enabled:false};
  }
  else if(url.pathname==='/api/creative-requests/'+other+'/offer'){creativeDrafts.offered=true;result={offered:true,offer_id:id};}
  else if(url.pathname==='/api/admin/creative-requests')result={items:[],has_more:false};
  else if(url.pathname==='/api/admin/growth')result={registrations:2,active:2,activation_mature:1,activation_mature_success:1,d1_returned:0,d1_eligible:0,template_users:1,share_users:0,send_users:1,published_packs:0,ai_attempts:1,ai_completed:1,tracking_since:'2026-12-31',campaigns:['beta','community','creator','social','telegram_ads'],sources:[{source:'community',registrations:2,eligible:1,activated_mature:1,sent:1,buyers:0}]};
  else if(url.pathname==='/api/admin/antifraud/scan'){fraudScanned=true;result={created:1,updated:1,detected:2,limited:false,automatic_sanctions:false};}
  else if(url.pathname==='/api/admin/antifraud/'+id+'/review'){const d=route.request().postDataJSON();assert.equal(d.decision,'dismissed');assert.equal(d.reason,'BOT проверено');fraudReviewed=true;result={status:'dismissed'};}
  else if(url.pathname==='/api/admin/antifraud')result={items:fraudScanned&&((url.searchParams.get('status')==='dismissed')===fraudReviewed)?[{case_id:id,kind:'like_referral_cluster',target_key:other,scan_day:'2027-01-01',evidence_count:5,status:fraudReviewed?'dismissed':'pending',decision_reason:fraudReviewed?'BOT проверено':''}]:[],has_more:false,financial_reviews_pending:0,automatic_sanctions:false,monitor:{enabled:true,health:"healthy",interval_minutes:15,last_success:"2027-01-01T00:00:00Z",runs:[{source:"automatic",status:"success",created_count:1,updated_count:1,ran_at:"2027-01-01T00:00:00Z"}]}};
  else if(url.pathname==='/api/admin/economy')result={items:[],counts:{pending:0,blocked:0,cleared:0},has_more:false,payouts_enabled:false};
  else if(url.pathname.endsWith('/export'))return route.fulfill({body:png,contentType:url.searchParams.get('format')==='webm'?'video/webm':'image/webp',headers});
  else if(url.pathname.startsWith('/api/works/verify/'))result={work_key:'AURA-'+id.toUpperCase(),original_sha256:'a'.repeat(64),title:'Тестовый стикер',author_key:id,author_name:'BOT автор',mine:true,moderation_status:'rejected',license:null};
  else if(url.pathname==='/api/moderation'){
    const reviewed=url.searchParams.get('reviewed')==='true';
    result={items:moderationItems.filter(x=>x.status===(reviewed?'approved':'pending')).map(x=>({...x,can_approve:!reviewed&&!x.mine&&x.technical_status!=='blocked',can_reject:!x.mine})),has_more:false};
  }
  else if(url.pathname.startsWith('/api/moderation/')&&url.pathname.endsWith('/review')){
    const item=moderationItems.find(x=>x.submission_id===url.pathname.split('/')[3]),d=route.request().postDataJSON();
    assert(item&&!item.mine);assert(d.reason.trim());assert(!d.approve||item.technical_status!=='blocked');
    item.status=d.approve?'approved':'rejected';result={submission_id:item.submission_id,status:item.status};
  }
  else if(url.pathname.endsWith('/image'))return route.fulfill({body:png,contentType:'image/png',headers});
  else if(url.pathname==='/api/studio/generate'){assert.equal(route.request().postDataJSON().consent,true);engineCalls.push(route.request().postDataJSON().engine);free=0;assets=[{asset_id:other,prompt:'Кот на Луне',preset_code:'cute_pet',is_watermarked:true},...assets];result={asset:assets[0]};}
  else if(url.pathname==='/api/studio/drawing'){assets=[{asset_id:other,prompt:'Рисунок от руки',preset_code:'manual_drawing',is_watermarked:false},...assets.filter(x=>x.asset_id!==other)];result={asset:assets[0]};}
  else if(url.pathname==='/api/market'){const scope=url.searchParams.get('scope');result={items:items.filter(x=>scope==='favorite'?x.favorite:scope==='liked'?x.liked:scope==='following'?x.following:scope==='reposted'?x.reposted:true),payments_enabled:commerce.marketPayments??false,price_tiers:wallet.price_tiers,offset:Number(url.searchParams.get('offset')||0),has_more:false};}
  else if(url.pathname.endsWith('/favorite')){items[0].favorite=route.request().postDataJSON().enabled;result={enabled:items[0].favorite};}
  else if(url.pathname.endsWith('/profile')){result={creator_key:id,author_name:'Автор',mine:false,work_count:1,followers:items[0].following?1:0,profile_likes:profileLiked?1:0,liked:profileLiked,following:items[0].following};}
  else if(url.pathname.startsWith('/api/creators/')&&url.pathname.endsWith('/like')){profileLiked=route.request().postDataJSON().enabled;result={enabled:profileLiked,profile_likes:profileLiked?1:0};}
  else if(url.pathname.endsWith('/repost')){items[0].reposted=route.request().postDataJSON().enabled;items[0].reposts=items[0].reposted?1:0;result={enabled:items[0].reposted,reposts:items[0].reposts};}
  else if(url.pathname.endsWith('/like')){items[0].liked=route.request().postDataJSON().enabled;items[0].likes=items[0].liked?1:0;result={enabled:items[0].liked,likes:items[0].likes};}
  else if(url.pathname.endsWith('/follow')){items[0].following=route.request().postDataJSON().enabled;result={enabled:items[0].following};}
  else if(url.pathname==='/api/community')result={guild:null,drops:[],leaderboard:[]};
  else if(url.pathname==='/api/contests')result={theme:'Тестовая тема',ends:'2026-12-31',joined:false,items:[],previous:[]};
  else if(url.pathname==='/api/packs'){
   if(route.request().method()==='POST'){let d=route.request().postDataJSON();packs.push({pack_id:pid,title:d.title,asset_ids:d.asset_ids});result={pack_id:pid};}
   else result={items:packs};
  }
  else if(url.pathname==='/api/packs/'+pid+'/publish'){
    assert.equal(route.request().postDataJSON().rights_confirmed,true);assert.equal(route.request().postDataJSON().emojis[packs[0].asset_ids[0]],'😂');assert.equal(route.request().postDataJSON().emojis[packs[0].asset_ids[1]],'🔥');packs[0].published_name='aura_fixture_by_AuraIA261bot';packs[0].publication_status='published';result={name:packs[0].published_name,url:'https://t.me/addstickers/'+packs[0].published_name};
  }
  else if(url.pathname==='/api/packs/'+pid+'/add'){
    const d=route.request().postDataJSON();const exists=packs[0].asset_ids.includes(d.asset_id);if(!exists)packs[0].asset_ids.push(d.asset_id);result={added:!exists,asset_count:packs[0].asset_ids.length};
  }
  else if(url.pathname==='/api/studio/character'){
    const d=route.request().postDataJSON();assert.equal(d.pack_id,pid);assert(['love','joy','thanks'].includes(d.emotion));assert.equal(d.consent,true);assert.equal(d.use_paid,false);assert(photo>0);
    photo--;const a={asset_id:d.emotion==='love'?variant:d.emotion==='joy'?'55555555-5555-4555-8555-555555555555':'66666666-6666-4666-8666-666666666666',prompt:'Aura Character · '+({love:'Любовь',joy:'Радость',thanks:'Спасибо'}[d.emotion]),preset_code:'character_'+d.emotion,is_watermarked:true};assets.unshift(a);packs[0].asset_ids.push(variant);result={asset:a,pack_added:true};
  }
  else if(url.pathname==='/api/reports')result={items:[]};
  else if(url.pathname==='/api/activity')result={xp:0,level:1,tasks:[],badges:[],stats:{}};
  else if(url.pathname==='/api/creator/draft'){const d=route.request().postDataJSON();assert.equal(d.asset_id,id);assert.equal(d.rights_confirmed,true);assert.equal(d.title,'BOT Стикер автора');creatorSubmissions.push({...d,submission_id:pid,status:'pending'});result={submission_id:pid,status:'pending'};}
  else if(url.pathname==='/api/creator/status')result={legacy_draft:null,active:false,market_enabled:false,free_publication_limit:3,free_publications_left:3,can_publish:true,pass_price_xtr:49,publication_limit:10,base_price_xtr:29,shares_percent:{platform:25,author:60,referral:5,reserve:10},ledger:[],submissions:creatorSubmissions,sales:0,earned_cents:0,referral_cents:0,held_cents:0,matured_cents:0,test_sales:{simulated:true,currency:'T★',sales:1,gross_xtr:29,author_cents:1740,platform_cents:870,referral_cents:0,reserve_cents:290,items:[{title:'Тестовая продажа',gross_xtr:29,author_cents:1740,platform_cents:870}]}};
  return route.fulfill({json:result,headers});
 });
 await page.goto(testUrl+(initialShare?"?share="+encodeURIComponent(initialShare):""));
 if(!guest&&!betaScenario)await page.waitForFunction(()=>document.querySelector('#creditCount')?.textContent==='1 HD');
 if(!betaScenario&&!initialShare){await page.locator('#homeCreate').waitFor();assert.equal(await page.locator('html').getAttribute('data-theme'),'light');assert(await page.locator('.play-art').isVisible());await page.waitForFunction(()=>document.querySelector('.play-art')?.naturalWidth>0);assert(await noOverflow(),'Play home overflow');await page.locator('#homeCreate').click();await page.locator('#topTheme').click();}
 function noOverflow(){return page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth);}
 return {ctx,page,errors,calls,postCalls,externalCalls,noOverflow,engineCalls,invite:()=>{invited=true;},setFull:v=>{full=v;}};
}
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_PATH||undefined,args:['--no-sandbox']});
 try{
 // Public-only work must not become purchasable merely because a beta wallet is available.
 {
  const {ctx,page,errors,postCalls}=await setup(browser,390,844,false,true,1,false,"ru",[],"",false,{saleEligible:false,marketPayments:true});
  await page.locator('[data-tab="market"]').click();await page.locator('#marketGrid').waitFor();
  assert.equal(await page.locator('[data-market-buy]').textContent(),'Подробнее');
  assert(await page.locator('#marketGrid').getByText('Не продаётся',{exact:true}).isVisible());
  await page.locator('[data-market-buy]').click();
  assert(await page.getByText('Работа только для просмотра. Купить её сейчас нельзя.').isVisible());
  assert.equal(await page.locator('#marketTestPanel,#shopPay,#testMarketPay').count(),0);
  assert(!postCalls.includes('/api/billing/create-invoice')&&!postCalls.includes('/api/test-wallet/purchase'));
  assert.equal(errors.length,0,errors.join('\n'));await ctx.close();
 }
 // A stale open catalog cannot advertise live checkout when the profile flag is closed.
 {
  const {ctx,page,errors,postCalls}=await setup(browser,390,844,false,false,1,false,"ru",[],"",false,{marketPayments:true});
  await page.locator('[data-tab="market"]').click();await page.locator('#marketGrid').waitFor();
  assert.equal(await page.locator('[data-market-buy]').textContent(),'Подробнее');
  await page.locator('[data-market-buy]').click();
  assert(await page.getByText('Оплата пока отключена. Stars не списываются.').isVisible());
  assert.equal(await page.locator('#shopPay').count(),0);
  assert(!postCalls.includes('/api/billing/create-invoice'));
  assert.equal(errors.length,0,errors.join('\n'));await ctx.close();
 }
 for(const [width,height] of [[320,568],[390,844],[430,932]]){
  const {ctx,page,errors,calls,postCalls,externalCalls,noOverflow,engineCalls}=await setup(browser,width,height);
  assert(await noOverflow(),'Studio horizontal overflow '+width);
  assert.equal(await page.locator('.studio-toolbox button').count(),3);
  assert.equal(await page.locator('.studio-composer').count(),1);await page.waitForFunction(()=>[...document.querySelectorAll('.visual-idea img')].length===4&&[...document.querySelectorAll('.visual-idea img')].every(i=>i.naturalWidth>0));
  assert.equal(await page.locator('#studioSimple').getAttribute('aria-pressed'),'true');
  assert.equal(await page.evaluate(()=>window.__qaExpand||0),0,'No automatic full-height expansion on launch');
  assert.equal(await page.locator('#studioAdvanced').isVisible(),false);
  assert(await page.locator('#generate').evaluate(el=>el.getBoundingClientRect().bottom<innerHeight),'Primary creation action in first viewport');
  assert.equal(await page.locator('#homeCreate,#myPacks').count(),0);
  assert(await page.locator('#prompt').evaluate(el=>el.getBoundingClientRect().top<innerHeight),'Prompt starts in first viewport');

  const nav=await page.locator('.nav button').evaluateAll(nodes=>nodes.map(n=>({tab:n.dataset.tab,x:n.getBoundingClientRect().x,center:n.getBoundingClientRect().x+n.getBoundingClientRect().width/2,y:n.getBoundingClientRect().bottom})));
  assert.equal(nav.length,5);assert.equal(nav[0].tab,'feed');assert.equal(nav[2].tab,'studio');assert(Math.abs(nav[2].center-width/2)<2);
  assert(nav.every(n=>Math.abs(n.y-nav[2].y)<2),'all tabs must share one row');

  assert.equal(await page.locator('html').getAttribute('data-theme'),'dark');
  await page.locator('[data-tab="feed"]').click();await page.locator('#feedGrid').waitFor();
  assert(await page.locator('#homeCreate').isVisible());assert(await page.locator('#homeSearch').isVisible());assert(await noOverflow(),'Feed overflow '+width);
  assert(await page.locator('.feed-art').count()>0);
  assert(await page.locator('.feed-art').evaluateAll(els=>els.every(el=>getComputedStyle(el).backgroundColor==='rgba(0, 0, 0, 0)')));
  assert(await page.getByText('Тестовый стикер',{exact:true}).isVisible());
  await page.locator('[data-feed-like]').click();await page.waitForFunction(()=>document.querySelector('[data-feed-like]')?.textContent==='♥ 1');
  assert.equal(await page.locator('[data-feed-save]').getAttribute('aria-pressed'),'false');
  await page.locator('[data-feed-save]').click();await page.waitForFunction(()=>document.querySelector('[data-feed-save]')?.getAttribute('aria-pressed')==='true');
  await page.locator('[data-feed-follow]').click();await page.waitForFunction(()=>document.querySelector('[data-feed-follow]')?.getAttribute('aria-pressed')==='true');
  await page.locator('[data-feed-author]').click();await page.locator('#publicLike').waitFor();
  await page.locator('[data-portfolio-work]').waitFor();await page.locator('#shareCreator').click();
  assert((await page.evaluate(()=>window.__qaTelegramLinks.at(-1))).includes(encodeURIComponent('https://t.me/AuraIA261bot?start=creator_'+id)));
  await page.locator('#publicLike').click();await page.waitForFunction(()=>document.querySelector('#publicLike')?.getAttribute('aria-pressed')==='true');
  await page.locator('#publicLike').click();await page.waitForFunction(()=>document.querySelector('#publicLike')?.getAttribute('aria-pressed')==='false');
  await page.locator('#closeModal').click();
  await page.locator('[data-feed-repost]').click();await page.waitForFunction(()=>document.querySelector('[data-feed-repost]')?.getAttribute('aria-pressed')==='true');
  await page.locator('[data-feed-filter="reposted"]').click();await page.locator('#feedGrid').waitFor();
  await page.locator('[data-feed-repost]').click();await page.getByText('Пока нет репостов').waitFor();
  await page.locator('[data-feed-filter="favorite"]').click();await page.locator('#feedGrid').waitFor();assert.equal(await page.locator('[data-feed-like]').getAttribute('aria-pressed'),'true');
  await page.locator('[data-feed-save]').click();await page.getByText('Избранное пока пусто').waitFor();
  await page.locator('[data-feed-filter="liked"]').click();await page.locator('#feedGrid').waitFor();assert.equal(await page.locator('[data-feed-save]').getAttribute('aria-pressed'),'false');
  await page.locator('[data-feed-like]').click();await page.getByText('Пока нет понравившихся работ').waitFor();
  await page.locator('[data-feed-filter="following"]').click();await page.locator('#feedGrid').waitFor();
  await page.locator('[data-feed-open]').first().click();await page.getByText('Оплата пока отключена. Stars не списываются.').waitFor();
  await page.locator('#shareWork').click();assert((await page.evaluate(()=>window.__qaTelegramLinks.at(-1))).includes(encodeURIComponent('https://t.me/AuraIA261bot?start=work_'+other)));
  await page.locator('#closeModal').click();
  await page.locator('[data-tab="studio"]').click();

  await page.locator('#topTheme').click();assert.equal(await page.locator('html').getAttribute('data-theme'),'light');assert(await noOverflow(),'Light UI overflow');
  await page.locator('#topTheme').click();assert.equal(await page.locator('html').getAttribute('data-theme'),'dark');
  await page.locator('[data-prompt-idea="0"]').click();assert((await page.locator('#prompt').inputValue()).includes('реакция'));assert(await page.locator('#generate').isEnabled());

  const beforeCopilot=postCalls.length;
  await page.locator('#studioAgents').click();await page.locator('#copilotBrief').fill('x'.repeat(1000));await page.locator('#copilotBuild').click();await page.locator('[data-copilot-variant="0"]').click();assert(await page.locator('#copilotApply').isDisabled());await page.locator('#copilotBrief').fill('BOT кот');
  await page.locator('#copilotKind').selectOption('pack');await page.locator('#copilotBuild').click();
  assert.equal(await page.locator('[data-copilot-variant]').count(),3);
  await page.locator('[data-copilot-variant="1"]').click();assert((await page.locator('#copilotResult').inputValue()).includes('удивлённое лицо'));
  await page.locator('#copilotApply').click();assert((await page.locator('#prompt').inputValue()).includes('BOT кот'));
  assert.equal(postCalls.length,beforeCopilot,'Local Copilot must never call provider');
  await page.locator('#studioAgents').click();await page.locator('#copilotAI').click();
  await page.locator('#agentRole').waitFor();
  assert(await page.locator('#agentRun').isDisabled());
  assert(!postCalls.includes('/api/studio/agents/run'));
  await page.locator('#agentRole').selectOption('prompt');
  await page.locator('#agentConsent').check();
  await page.locator('#agentRun').click();
  await page.locator('#agentResult').waitFor();
  assert.equal(await page.locator('#agentResult').inputValue(),'Кот в космосе');
  assert((await page.locator('#agentsQuota').textContent()).includes('3/4'));
  assert(await noOverflow(),'Agent sheet overflow '+width);
  await page.locator('#agentApply').click();
  assert.equal(await page.locator('#prompt').inputValue(),'Кот в космосе');
  assert(!postCalls.includes('/api/studio/generate'));
  const beforeQuick=postCalls.length;
  await page.locator('#studioPro').click();assert(await page.locator('#studioAdvanced').isVisible());assert.equal(await page.evaluate(()=>window.__qaExpand),1);
  assert.equal(await page.locator('#prompt').inputValue(),'Кот в космосе');
  await page.locator('#studioSimple').click();assert(!(await page.locator('#studioAdvanced').isVisible()));
  page.once('dialog',d=>d.dismiss());await page.locator('#quickCopilot').click();
  assert.equal(postCalls.length,beforeQuick,'Declining consent must not send a POST');
  page.once('dialog',d=>d.accept());await page.locator('#quickCopilot').click();
  await page.locator('#studioSuggestion').waitFor();await page.locator('#quickApply').click();
  assert.equal(await page.locator('#prompt').inputValue(),'Кот в космосе');
  assert.equal(postCalls.length,beforeQuick+1);assert(!postCalls.includes('/api/studio/generate'));
  // Prompt is account-scoped and survives mini-app reload; clearing removes it.
  const savedText=await page.locator('#prompt').inputValue();
  assert(await page.locator('#textDraftStatus').textContent()==='Черновик сохранён на устройстве');
  await page.reload();await page.waitForFunction(()=>document.querySelector('#creditCount')?.textContent==='1 HD');
  assert.equal(await page.locator('#prompt').inputValue(),savedText);
  await page.locator('#clearTextDraft').click();assert.equal(await page.locator('#prompt').inputValue(),'');
  assert.equal(await page.evaluate(()=>localStorage.getItem('aura:text-draft:v1:12345')),null);
  await page.locator('[data-prompt-idea="0"]').click();
  await page.locator('[data-tab="gallery"]').click();await page.locator('#galleryPreview').waitFor();
  assert(await page.locator('#galleryLibrary').evaluate(el=>el.getBoundingClientRect().top<document.getElementById('galleryPreview').getBoundingClientRect().top));
  await page.locator('#returnChat').click();assert.equal(await page.evaluate(()=>window.__qaClose),1);
  await page.locator('#exportSticker').click();await page.locator('[data-export-fx="wiggle"]').click();assert.equal(await page.locator('#exportImage').getAttribute('data-effect'),'wiggle');await page.locator('#exportVideo').click();await page.waitForFunction(()=>document.getElementById('exportStatus')?.textContent.includes('Файл готов.'));assert(calls.some(p=>p.endsWith('/export')));assert(await noOverflow(),'Export modal overflow');await page.locator('#closeModal').click();
  await page.locator('[data-tab="studio"]').click();
  const beforePlans=postCalls.length;
  await page.locator('#aiPlans').click();await page.locator('[data-ai-buy="ai_pack_30"]').waitFor();
  assert.equal(await page.locator('[data-ai-buy]').count(),4);
  assert.equal(await page.locator('[data-ai-buy]:disabled').count(),4);
  assert((await page.locator('#aiPlanList').textContent()).includes('129 ★'));
  assert(await noOverflow(),'AI plans overflow');assert.equal(postCalls.length,beforePlans,'Opening catalog must never create invoice');
  await page.locator('#closeModal').click();
  const ad=slot=>page.locator('[data-ad-slot="'+slot+'"]');
  assert(await ad('studio').isVisible());
  const beforeAdPosts=postCalls.length,beforeQuota=await page.locator('.page-heading .tag').textContent();
  await page.locator('[data-ad-open="studio"]').click();
  assert(await ad('studio').getByText('Тестовое действие завершено.',{exact:false}).isVisible());
  assert.equal(postCalls.length,beforeAdPosts,'demo ad must never send a POST');
  assert.equal(await page.locator('.page-heading .tag').textContent(),beforeQuota,'demo must not change quota');
  await page.locator('[data-ad-preview="studio"]').click();
  assert(await ad('studio').locator('[data-ad-creative]').isVisible());
  assert(await ad('studio').getByText('Локальная демонстрация.',{exact:false}).isVisible());
  assert.equal(postCalls.length,beforeAdPosts,'creative preview must not send a POST');
  assert(await noOverflow(),'ad preview overflow');
  if(width===390)await ad('studio').screenshot({path:'/tmp/aura-ad-studio.png'});
  await page.locator('[data-ad-dismiss="studio"]').click();
  assert.equal(await ad('studio').count(),0);
  assert.equal(await page.locator('#studioStyle').isVisible(),false);
  assert.equal(await page.locator('#studioStyle').inputValue(),'custom');
  assert.equal(await page.locator('#openTemplates').count(),0);
  const beforeTemplates=postCalls.length;
  await page.locator('#heroTemplates').click();assert.equal(await page.locator('[data-template]').count(),20);
  assert.equal(await page.locator('.template-stage').evaluate(el=>getComputedStyle(el).backgroundColor),'rgba(0, 0, 0, 0)');
  const templateScroll=page.locator('.template-scroll');
  const geometry=await templateScroll.evaluate(el=>({height:el.clientHeight,full:el.scrollHeight,grid:el.querySelector('.template-library').clientHeight,gridFull:el.querySelector('.template-library').scrollHeight}));
  assert(geometry.height>100&&geometry.full>geometry.height,'Template scroll area must remain usable');assert.equal(geometry.grid,geometry.gridFull,'Template grid must not clip rows');
  await page.locator('[data-template]').last().scrollIntoViewIfNeeded();
  assert(await page.locator('[data-template]').last().evaluate(el=>{const a=el.getBoundingClientRect(),b=el.closest('.template-scroll').getBoundingClientRect();return a.bottom<=b.bottom+1&&a.top>=b.top-1;}),'Last template fully reachable');
  assert(await page.locator('#templateEdit').evaluate(el=>{const r=el.getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight;}),'Template actions stay visible');
  await templateScroll.evaluate(el=>el.scrollTop=0);
  await page.locator('[data-template-group="Игры"]').click();assert.equal(await page.locator('[data-template]').count(),3);await page.locator('[data-template-group="Все"]').click();await page.locator('[data-template="2"]').click();await page.locator('[data-template-look="neon"]').click();await page.locator('#templateBg').click();assert.equal(await page.locator('.template-stage').getAttribute('data-bg'),'1');assert.equal(await page.locator('.template-stage').evaluate(el=>getComputedStyle(el).backgroundColor),'rgb(247, 243, 233)');await page.locator('#templateText').fill('МОЙ ТЕКСТ');
  await page.locator('[data-template-color="#8ce2bd"]').click();
  assert(await page.locator('#templatePreview').evaluate(c=>c.getContext('2d').getImageData(256,256,1,1).data[3]>0));
  assert(await noOverflow(),'Template modal overflow');assert.equal(postCalls.length,beforeTemplates,'template must not spend generation quota');
  await page.locator('#templateEdit').click();await page.locator('#drawCanvas').waitFor();
  assert(await page.locator('#drawCanvas').evaluate(c=>c.getContext('2d').getImageData(256,256,1,1).data[3]>0));
  assert.equal(await page.locator('#drawingName').inputValue(),'МОЙ ТЕКСТ');
  await page.locator('#closeModal').click();await page.evaluate(()=>localStorage.removeItem('aura-drawing-v1:12345'));
  assert.equal(postCalls.length,beforeTemplates,'local template editing must not call server');
  await page.locator('#studioPro').click();
  assert.equal(await page.locator('#studioStyle option').count(),28);assert.equal(await ad('studio').count(),0,'dismissal persists after rerender');
  await page.locator('#prompt').fill('Кот на Луне');await page.locator('#studioStyle').selectOption('space');
  assert.equal(await page.locator('#prompt').inputValue(),'Кот на Луне','prompt should survive style change');
  await page.locator('#studioStyle').selectOption('custom');
  assert.equal(await page.locator('#prompt').inputValue(),'Кот на Луне');
  const beforeBuilder=postCalls.length;
  await page.locator('#promptDetails').click();await page.locator('#vScene').fill('чёткий контур');await page.locator('#vLight').selectOption('Неоновый');await page.locator('#vAvoid').fill('буквы');
  assert(await noOverflow(),'Prompt builder overflow');
  await page.locator('#vPromptUse').click();assert((await page.locator('#prompt').inputValue()).startsWith('Кот на Луне'));assert((await page.locator('#prompt').inputValue()).includes('чёткий контур'));assert((await page.locator('#prompt').inputValue()).includes('Неоновый'));assert.equal(postCalls.length,beforeBuilder);
  await page.locator('#promptDetails').click();assert.equal(await page.locator('[data-vprompt-restore]').count(),3);await page.locator('#closeModal').click();
  await page.locator('#prompt').fill('Кот на Луне');
  const beforeEngine=postCalls.length;
  await page.locator('[data-engine="flux_klein"]').click();
  assert.equal(await page.locator('[data-engine="flux_klein"]').getAttribute('aria-pressed'),'true');
  assert.equal(postCalls.length,beforeEngine,'engine selection must not call provider');
  if(width===390)await page.screenshot({path:'/tmp/aura-studio-new.png'});

  page.once('dialog',d=>d.accept());await page.locator('#generate').click();await page.locator('#galleryPreview').waitFor();assert.equal(engineCalls.at(-1),'flux_klein');assert.equal(await page.locator('[data-tab="gallery"]').getAttribute('aria-current'),'page');
  assert(await noOverflow(),'Gallery overflow');assert(await ad('gallery').isVisible());
  assert(await page.getByText('Фон только для проверки · файл не меняется').isVisible());
  assert(await page.getByText('Водяной знак остаётся в скачанном файле и при отправке, пока не открыт чистый экспорт.').isVisible());
  const stickerSurface=()=>page.locator('#galleryPreview .preview-stage').evaluate(el=>({image:getComputedStyle(el).backgroundImage,color:getComputedStyle(el).backgroundColor}));
  assert.deepEqual(await stickerSurface(),{image:'none',color:'rgba(0, 0, 0, 0)'});
  await page.locator('#galleryContrast').click();assert.deepEqual(await stickerSurface(),{image:'none',color:'rgb(21, 18, 29)'});
  await page.locator('#galleryContrast').click();assert.deepEqual(await stickerSurface(),{image:'none',color:'rgb(255, 255, 255)'});
  await page.locator('#galleryContrast').click();assert.deepEqual(await stickerSurface(),{image:'none',color:'rgba(0, 0, 0, 0)'});
  assert(await page.locator('.thumb-art').count()>0);
  assert(await page.locator('.thumb-art').evaluateAll(els=>els.every(el=>getComputedStyle(el).backgroundImage==='none'&&getComputedStyle(el).backgroundColor==='rgba(0, 0, 0, 0)')));
  await page.locator('#topTheme').click();assert.deepEqual(await stickerSurface(),{image:'none',color:'rgba(0, 0, 0, 0)'});
  await page.locator('#topTheme').click();assert.deepEqual(await stickerSurface(),{image:'none',color:'rgba(0, 0, 0, 0)'});
  assert(!html.includes('repeating-conic-gradient'),'Checkerboard background must not return');
  await page.locator('[data-gallery-filter="clean"]').click();assert.equal(await page.locator('[data-asset]:visible').count(),1);
  await page.locator('[data-gallery-filter="drawing"]').click();assert(await page.locator('#galleryEmpty').isVisible());
  await page.locator('[data-gallery-filter="all"]').click();
  await page.locator('#gallerySearch').fill('Тестовый');assert.equal(await page.locator('[data-asset]:visible').count(),1);
  await page.locator('[data-asset="'+id+'"]').click();assert(await page.locator('#editSaved').isVisible());
  await page.locator('[data-tab="studio"]').click();await page.locator('#openEditor').click();
  assert(await page.locator('#drawCanvas').isVisible());assert.equal(await page.locator('#modal [data-ad-slot]').count(),0,'no ads in drawing editor');assert(await noOverflow(),'Editor overflow');
  const canvas=await page.locator('#drawCanvas').boundingBox();await page.mouse.move(canvas.x+canvas.width/2,canvas.y+canvas.height/2);await page.mouse.down();await page.mouse.move(canvas.x+canvas.width*.7,canvas.y+canvas.height*.7);await page.mouse.up();
  await page.locator('[data-editor-tab="edit"]').click();// Local one-click flat background removal and autofit: no provider use.
  await page.evaluate(()=>{const c=document.getElementById('drawCanvas'),x=c.getContext('2d');x.fillStyle='#fff';x.fillRect(0,0,512,512);x.fillStyle='#e43649';x.fillRect(156,156,200,200);});
  const n=postCalls.length;
  await page.locator('#drawAutoCut').click();assert.equal(await page.evaluate(()=>document.querySelector('#drawCanvas').getContext('2d').getImageData(0,0,1,1).data[3]),0);
  await page.locator('[data-editor-tab="draw"]').click();assert(await page.locator('[data-drawtool="restore"]').isEnabled());
  await page.locator('[data-drawtool="restore"]').click();const restoreBox=await page.locator('#drawCanvas').boundingBox();await page.mouse.click(restoreBox.x+restoreBox.width/8,restoreBox.y+restoreBox.height/8);
  assert.equal(await page.locator('#drawCanvas').evaluate(c=>c.getContext('2d').getImageData(64,64,1,1).data[3]),255);
  await page.locator('#drawUndo').click();assert.equal(await page.locator('#drawCanvas').evaluate(c=>c.getContext('2d').getImageData(64,64,1,1).data[3]),0);
  await page.locator('#drawRedo').click();assert.equal(await page.locator('#drawCanvas').evaluate(c=>c.getContext('2d').getImageData(64,64,1,1).data[3]),255);
  await page.locator('#drawUndo').click();await page.locator('#drawUndo').click();
  assert.equal(await page.locator('#drawCanvas').evaluate(c=>c.getContext('2d').getImageData(0,0,1,1).data[3]),255);
  assert(await page.locator('[data-drawtool="restore"]').isDisabled());await page.locator('[data-editor-tab="edit"]').click();
  // Landscape photo has transparent margins. Fast preparation preserves the object and supports undo.
  await page.evaluate(()=>{const c=document.getElementById('drawCanvas'),x=c.getContext('2d');x.clearRect(0,0,512,512);x.fillStyle='#fff';x.fillRect(0,96,512,320);x.fillStyle='#e43649';x.fillRect(156,156,200,200);});
  await page.locator('#drawStickerReady').click();assert.equal(await page.evaluate(()=>document.querySelector('#drawCanvas').getContext('2d').getImageData(0,100,1,1).data[3]),0);
  assert.equal(await page.evaluate(()=>document.querySelector('#drawCanvas').getContext('2d').getImageData(256,256,1,1).data[0]),228);
  await page.locator('#drawUndo').click();assert.equal(await page.evaluate(()=>document.querySelector('#drawCanvas').getContext('2d').getImageData(0,100,1,1).data[3]),255);
  await page.locator('#drawAutoCut').click();assert.equal(await page.evaluate(()=>document.querySelector('#drawCanvas').getContext('2d').getImageData(0,100,1,1).data[3]),0);
  await page.locator('#drawFit').click();assert.equal(await page.evaluate(()=>document.querySelector('#drawCanvas').getContext('2d').getImageData(256,256,1,1).data[3]),255);assert.equal(postCalls.length,n);
  await page.locator('#drawLayer').click();assert((await page.locator('#layerState').textContent()).includes('2 слоя'));await page.locator('#drawMerge').click();
  await page.locator('#drawUndo').click();assert((await page.locator('#layerState').textContent()).includes('2 слоя'));await page.locator('#drawRedo').click();assert((await page.locator('#layerState').textContent()).includes('1 слой'));await page.locator('#drawUndo').click();
  await page.locator('[data-editor-tab="save"]').click();await page.locator('#drawingName').fill('Слои сохранены');await page.locator('#drawLocal').click();
  await page.locator('#closeModal').click();await page.locator('#openEditor').click();await page.locator('[data-editor-tab="edit"]').click();await page.waitForFunction(()=>document.querySelector('#layerState')?.textContent.includes('2 слоя'));
  await page.locator('[data-editor-tab="save"]').click();assert.equal(await page.locator('#drawingName').inputValue(),'Слои сохранены');
  await page.locator('[data-editor-tab="color"]').click();assert(await page.locator('#drawPalette').isVisible());await page.locator('#drawAiToggle').click();assert(await page.locator('#drawAiPanel').isVisible());assert(await page.locator('#drawAiRun').isDisabled());
  await page.locator('[data-editor-tab="draw"]').click();
  if(width===390)await page.screenshot({path:'/tmp/aura-editor-new.png'});
  await page.locator('[data-editor-tab="save"]').click();await page.locator('#drawingName').fill('Тест');await page.locator('#drawGallery').click();await page.locator('#galleryPreview').waitFor();assert(calls.includes('/api/studio/drawing'));
  assert.equal(await page.locator('#openCharacter').count(),0,'Character entry belongs to studio');await page.locator('[data-tab="studio"]').click();
  await page.locator('#openCharacter').click();await page.locator('#characterTitle').fill('Тест персонажа');await page.locator('#characterBase').selectOption(id);await page.locator('#characterCreate').click();await page.locator('#characterGenerate').waitFor();
  assert(await page.locator('#characterGenerate').isDisabled());await page.locator('#characterSeries').click();await page.locator('[data-emotion="love"]').click();await page.locator('#characterConsent').check();assert(await page.locator('#characterGenerate').isDisabled(),'series cannot exceed quota');await page.locator('#characterSeries').click();await page.locator('[data-emotion="love"]').click();await page.locator('#characterConsent').check();assert(await page.locator('#characterGenerate').isEnabled());
  await page.locator('#characterGenerate').click();await page.locator('#characterResult').waitFor();assert.equal(postCalls.filter(x=>x==='/api/studio/character').length,1);assert(await page.locator('#characterGenerate').isDisabled());assert(await page.getByText('2 / 12',{exact:true}).isVisible());
  await page.locator('#characterResult').click();await page.locator('#galleryPreview').waitFor();assert.equal(await page.locator('.preview-caption').textContent(),'Aura Character · Любовь');
  await page.locator('[data-tab="market"]').click();await page.locator('#marketGrid').waitFor();assert(await noOverflow(),'Market overflow');
  assert(await page.getByText('29 ★',{exact:true}).isVisible());
  assert(await ad('market').isVisible());
  await page.locator('[data-ad-open="market"]').click();assert(await ad('market').getByText('Это образец рекламной карточки',{exact:false}).isVisible());
  if(width===390)await page.screenshot({path:'/tmp/aura-market-new.png'});
  await page.locator('[data-market-buy]').click();assert(await page.getByText('Оплата пока отключена. Stars не списываются.').isVisible());assert(await page.getByRole('button',{name:'Оплатить 29 ★'}).isDisabled());assert.equal(await page.locator('#modal [data-ad-slot]').count(),0,'no ads during checkout');await page.locator('#closeModal').click();
  await page.locator('[data-favorite]').click();await page.waitForFunction(()=>document.querySelector('[data-favorite]')?.getAttribute('aria-pressed')==='true');
  await page.locator('#marketFilters summary').click();await page.locator('#marketCategory').selectOption('animals');await page.locator('#marketGrid').waitFor();assert.equal(await page.locator('#marketCategory').inputValue(),'animals');await page.locator('.applied-filters').getByText('Животные',{exact:true}).waitFor();assert(await page.locator('#marketClearVisible').isVisible());await ad('market').waitFor({state:'detached'});await page.locator('#marketClearVisible').click();await page.locator('.applied-filters').waitFor({state:'detached'});await page.locator('#marketGrid').waitFor();assert.equal(await page.locator('#marketCategory').inputValue(),'');assert.equal(await page.locator('.applied-filters').count(),0);
  await page.locator('[data-tab="feed"]').click();await page.locator('#feedRaids').click();await page.locator('#createGuild').waitFor();assert(await ad('raids').isVisible());await page.locator('[data-community-tab="drops"]').click();assert.equal(await page.locator('[data-tab="feed"]').getAttribute('aria-current'),'page');assert(await page.getByText('Коллекция Aura').isVisible());assert(await ad('drops').isVisible());await page.locator('#creativeChallenge').click();await page.locator('#challengePanel').getByText('Тестовая тема').waitFor();assert(await ad('contests').isVisible());await page.locator('[data-ad-open="contests"]').click();assert(await ad('contests').getByText('Тестовое размещение',{exact:false}).isVisible());await page.locator('#closeModal').click();
  await page.locator('[data-tab="profile"]').click();assert(await page.locator('#adminOpen').isVisible());assert(await noOverflow(),'Profile overflow');await page.locator('#creatorMarket').click();await page.locator('#creatorWorksTab').waitFor();assert(await page.locator('#creatorSaveDraft').isVisible());assert(await page.getByText('Начните бесплатно',{exact:true}).isVisible());assert(await page.getByText('60%',{exact:true}).isVisible());assert(await ad('creator').isVisible());await page.locator('#creatorIncomeTab').click();assert(await page.getByText('Финансовый реестр',{exact:true}).isVisible());assert(await page.locator('#testSellerSales').isVisible());assert(await page.locator('#testSellerSales').getByText('Тестовая продажа',{exact:true}).isVisible());assert(await noOverflow(),'Creator income overflow');assert(!(await ad('creator').isVisible()),'no ad in financial ledger');await page.locator('#closeModal').click();
  assert.equal(errors.length,0,errors.join('\n'));assert.equal(externalCalls.length,0,externalCalls.join(','));assert(!postCalls.some(x=>x.includes('/ads/')||x.includes('rewarded')));assert(!calls.some(x=>x.includes('create-invoice')));assert(!calls.some(x=>x.includes('/studio/edit')));
  console.log('PASS '+width+'×'+height+' — navigation, styles, generation fixture, gallery, drawing, editor layers, marketplace, community/admin links');await ctx.close();
 }
 const {ctx,page,errors}=await setup(browser,390,844,true);assert(await page.locator('#generate').isDisabled());assert(await page.locator('[data-ad-slot="studio"]').isVisible());await page.locator('[data-ad-open="studio"]').click();assert(await page.locator('#generate').isDisabled());await page.locator('#studioAgents').click();await page.locator('#copilotBrief').fill('BOT локально');await page.locator('#copilotBuild').click();await page.locator('[data-copilot-variant="0"]').click();await page.locator('#copilotApply').click();assert((await page.locator('#prompt').inputValue()).includes('BOT локально'));assert(await page.locator('#generate').isDisabled());await page.locator('#openCharacter').click();assert(await page.getByText('Создание коллекций доступно в Telegram.').isVisible());await page.locator('#closeModal').click();await page.locator('#openEditor').click();assert(await page.locator('#drawGallery').isDisabled());assert(await page.locator('#drawSave').isEnabled());assert.equal(errors.length,0,errors.join('\n'));console.log('PASS guest — AI and gallery gated, local tools available');await ctx.close();
 // Task-oriented journey: create pack from selected work, append a second owned work, photo opens local tools.
 {
  const {ctx,page,errors,postCalls,noOverflow}=await setup(browser,390,844);
  await page.locator('[data-recent-asset="'+id+'"]').click();await page.locator('#galleryPreview').waitFor();
  await page.locator('#addToPack').click();await page.locator('#newPackTitle').fill('Мои реакции');
  await page.locator('#newPackWithAsset').click();await page.locator('#packPanel').getByText('Мои реакции',{exact:true}).waitFor();
  await page.locator('#packPicker [data-pack-thumb]:not([hidden])').first().waitFor();
  await page.locator('#packTitle').fill('Проверка выбора');await page.locator('#packPicker [data-pack-asset]').first().check();
  assert.equal(await page.locator('#packSelected').textContent(),'1 / 12');assert(await page.locator('#packSave').isEnabled());
  await page.locator('#packSearch').fill('нет такого стикера');assert.equal(await page.locator('#packPicker [data-pack-asset]').count(),0);assert.equal(await page.locator('#packSelected').textContent(),'1 / 12');
  await page.locator('#packSearch').clear();assert(await page.locator('#packPicker [data-pack-asset]').first().isChecked());
  await page.locator('#closeModal').click();await page.locator('[data-tab="studio"]').click();
  const sample=await page.evaluate(()=>{const c=document.createElement('canvas');c.width=320;c.height=200;const x=c.getContext('2d');x.fillStyle='#fff';x.fillRect(0,0,320,200);x.fillStyle='#e43649';x.fillRect(80,40,160,120);return c.toDataURL('image/png').split(',')[1];});
  const fileChooser=page.waitForEvent('filechooser');await page.locator('#openPhotoEditor').click();const chooser=await fileChooser;
  await chooser.setFiles({name:'photo.png',mimeType:'image/png',buffer:Buffer.from(sample,'base64')});
  await page.waitForFunction(()=>document.querySelector('#drawCanvas')?.getContext('2d').getImageData(256,256,1,1).data[0]===228);
  await page.locator('[data-editor-pane="edit"]').waitFor();assert(await page.locator('#drawStickerReady').isVisible());assert(!(await page.locator('#drawAiPanel').isVisible()));
  await page.locator('#closeModal').click();await page.locator('#prompt').fill('Ещё один стикер');
  page.once('dialog',d=>d.accept());await page.locator('#generate').click();await page.locator('#galleryPreview').waitFor();await page.locator('#addToPack').click();
  await page.locator('[data-pack-add]').click();await page.locator('#packPanel').getByText('2 PNG',{exact:true}).waitFor();
  assert(postCalls.includes('/api/packs/'+pid+'/add'));assert(!postCalls.includes('/api/studio/edit'));assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));
  await page.locator('[data-pack-publish]').click();
  assert(await page.locator('#publishConfirm').isDisabled());assert.equal(await page.locator('[data-publish-emoji]').count(),2);
  await page.locator('[data-publish-emoji]').first().selectOption('😂');await page.locator('[data-publish-emoji]').nth(1).selectOption('🔥');
  assert(await noOverflow(),'Pack emoji overflow');await page.locator('#publishRights').check();await page.locator('#publishConfirm').click();
  await page.locator('[data-pack-install]').waitFor();
  assert(postCalls.includes('/api/packs/'+pid+'/publish'));
  await page.locator('[data-pack-install]').click();
  await page.locator('[data-pack-share]').click();
  const links=await page.evaluate(()=>window.__qaTelegramLinks);
  assert.equal(links[0],'https://t.me/addstickers/aura_fixture_by_AuraIA261bot');
  assert.equal(new URL(links[1]).searchParams.get('url'),links[0]);
  assert.equal(errors.length,0,errors.join('\n'));
  console.log('PASS native publication, install and share links (Telegram fixture)');
  console.log('PASS quick pack, existing collection, photo-first workflow');await ctx.close();
 }

 // VIBE Lab stays local and beta enrollment is admin-only.
 {
  const {ctx,page,errors,postCalls,noOverflow}=await setup(browser,390,844);
  await page.locator('[data-tab="feed"]').click();await page.locator('#feedRaids').click();await page.locator('#vibeLab').click();
  const before=postCalls.length;
  await page.locator('[data-lab-like="0"]').click();assert((await page.locator('[data-lab-like="0"]').textContent()).includes('отмечен'));
  await page.locator('#labComment0').fill('<img src=x onerror=alert(1)>');await page.locator('[data-lab-comment="0"]').click();assert(await page.getByText('<img src=x onerror=alert(1)>',{exact:true}).isVisible());
  await page.locator('[data-lab-tab="resale"]').click();assert((await page.locator('#labResult').textContent()).includes('+0.25'));
  await page.locator('#labPrice').fill('20');assert((await page.locator('#labResult').textContent()).includes('-14.00'));
  await page.locator('[data-lab-tab="duel"]').click();await page.locator('[data-lab-kind="crew"]').click();await page.locator('#labTeam').fill('Neon Crew');await page.locator('[data-lab-duel="0"]').click();await page.locator('#labEnter').click();assert(await page.locator('#labCreate').isVisible());
  await page.locator('#labCreate').click();assert((await page.locator('#prompt').inputValue()).includes('Город будущего'));assert.equal(postCalls.length,before);
  await page.locator('[data-tab="profile"]').click();await page.locator('#betaGuide').click();await page.locator('#betaFeedback').click();assert((await page.locator('#reportMessage').inputValue()).includes('Шаги:'));assert(!(await page.locator('#reportMessage').inputValue()).includes('v2.18'));await page.locator('#closeModal').click();
  await page.locator('#adminLaunch').click();await page.locator('#launchPanel').getByText('Общий остаток попыток').waitFor();assert(await page.locator('#launchPanel').getByText('20 / 30',{exact:true}).isVisible());assert(await page.locator('#launchFragment').isVisible());assert(await noOverflow());await page.locator('#launchReconcile').click();await page.locator('#reconcilePanel').getByText('149 XTR',{exact:true}).waitFor();await page.getByText('Начало checkout',{exact:true}).waitFor();await page.locator('#reconcilePending').click();await page.getByText('Ссылка не сохранена',{exact:true}).waitFor();assert(await noOverflow());await page.locator('#reconcileException').click();await page.locator('#reconcilePanel').getByText('Нет записей для сверки.').waitFor();assert(await noOverflow());assert(!postCalls.includes('/api/admin/payment-reconciliation'));await page.locator('#closeModal').click();await page.locator('#adminLaunch').click();await page.locator('#launchGrowth').click();await page.locator('#growthPanel [data-campaign-link]').first().waitFor();assert.equal(await page.locator('[data-campaign-link]').count(),5);
  assert(await page.locator('[data-campaign-link="https://t.me/AuraIA261bot?start=src_community"]').isVisible());
  assert((await page.locator('#growthPanel').textContent()).includes('2 новых'));assert(await noOverflow());await page.locator('#closeModal').click();
  await page.locator('#adminOpen').click();await page.locator('#adminUsers').click();await page.locator('[data-beta="34567"]').click();await page.locator('#betaApply').waitFor();
  page.once('dialog',d=>d.accept());await page.locator('#betaApply').click();await page.getByText('Отозвать доступ',{exact:true}).waitFor();assert(postCalls.includes('/api/admin/testers/34567'));
  page.once('dialog',d=>d.accept());await page.locator('#betaApply').click();await page.getByText('Предоставить тестовый доступ',{exact:true}).waitFor();
  assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));assert(!postCalls.includes('/api/billing/create-invoice'));
  console.log('PASS VIBE lab isolation, safe comments, beta grants and feedback');await ctx.close();
 }
 // Persistent beta checklist: fixture responses simulate server persistence.
 {
  const {ctx,page,errors,noOverflow}=await setup(browser,320,568);
  await page.locator('[data-tab="profile"]').click();await page.locator('#betaGuide').click();
  const panel=page.locator('#betaChecklistPanel');
  await panel.getByText('Проверено 0 из 3',{exact:true}).waitFor();
  await panel.locator('[data-beta-task="access"]').selectOption('passed');
  await panel.getByText('Проверено 1 из 3',{exact:true}).waitFor();
  await panel.locator('[data-beta-task="tabs"]').selectOption('issue');
  await panel.getByText('Проверено 2 из 3',{exact:true}).waitFor();
  await panel.locator('[data-beta-filter="issue"]').click();
  assert.equal(await panel.locator('[data-beta-task]').count(),1);
  await panel.locator('[data-beta-issue="tabs"]').click();
  assert((await page.locator('#reportMessage').inputValue()).includes('Навигация'));
  await page.locator('#closeModal').click();await page.locator('#betaGuide').click();
  await panel.getByText('Проверено 2 из 3',{exact:true}).waitFor();
  await panel.locator('[data-beta-task="ai_text"]').selectOption('blocked');
  await panel.locator('[data-beta-task="ai_text"]').locator('option:checked').filter({hasText:'Не удалось'}).waitFor({state:'attached'});
  await panel.locator('[data-beta-filter="todo"]').click();
  assert.equal(await panel.locator('[data-beta-task]').count(),1);
  assert(await noOverflow());
  await page.locator('#closeModal').click();
  await page.locator('#adminOpen').click();await page.locator('#adminVolunteerQueue').click();await page.getByText('@BOT_volunteer',{exact:true}).waitFor();await page.locator('[data-volunteer="34567"]').click();await page.locator('#betaTesterProgress').click();
  await panel.getByText('Проверено 2 из 3',{exact:true}).waitFor();
  assert.equal(await panel.locator('select').count(),0);assert(await noOverflow());
  assert.equal(errors.length,0,errors.join('\n'));console.log('PASS beta checklist: persistence, filters, issues, blocked, read-only owner');await ctx.close();
 }
 // Real beta request UI, with synthetic API responses only.
 {
  const {ctx,page,errors,postCalls,noOverflow}=await setup(browser,390,844);
  await page.locator('[data-tab="profile"]').click();await page.locator('#creativeOrders').click();
  await page.getByText('BOT пример заявки',{exact:true}).waitFor();
  await page.locator('[data-order-offer]').click();await page.getByRole('button',{name:'Вы откликнулись'}).waitFor();
  await page.locator('#ordersCreate').click();await page.locator('#requestTitle').fill('BOT новая заявка');await page.locator('#requestBrief').fill('Оригинальный набор эмоций');await page.locator('#requestRights').check();await page.locator('#requestSubmit').click();
  await page.getByText('BOT новая заявка',{exact:true}).waitFor();await page.getByText('На модерации',{exact:true}).waitFor();
  assert(postCalls.includes('/api/creative-requests'));assert(!postCalls.includes('/api/billing/create-invoice'));
  await page.locator('#ordersModerate').click();await page.getByText('На модерации ничего нет.').waitFor();
  assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));console.log('PASS creative orders beta: create, offer, moderation, no invoice');await ctx.close();
 }
 // Purchase from the card, receipt and direct gallery-to-author flow.
 {
  const {ctx,page,errors,postCalls,noOverflow}=await setup(browser,320,568,false,true,1,false,"ru",[{asset_id:variant,prompt:"BOT второй стикер",preset_code:"manual_drawing",is_watermarked:false,work_key:"AURA-"+variant.toUpperCase()}]);
  await page.locator('[data-tab="market"]').click();await page.locator('[data-market-buy]').click();
  await page.locator('#testMarketPay').waitFor();
  assert(await page.getByText('После покупки',{exact:true}).isVisible());
  assert(await page.getByText('4971 T★',{exact:true}).isVisible());
  await page.locator('#testMarketPay').click();
  await page.getByText('✓ Тестовая покупка сохранена',{exact:true}).waitFor();
  assert.equal(postCalls.filter(x=>x==='/api/test-wallet/purchase').length,1);
  await page.locator('#marketReceipt').click();await page.locator('#marketPurchasesPanel').getByText('Тестовый стикер',{exact:true}).waitFor();
  assert(await page.locator('[data-market-refund]').isVisible());
  await page.locator('#closeModal').click();await page.locator('[data-market-buy]').click();
  await page.getByText('✓ Тестовая покупка сохранена',{exact:true}).waitFor();assert.equal(await page.locator('#testMarketPay').count(),0);
  await page.locator('#closeModal').click();
  await page.locator('[data-tab="gallery"]').click();await page.locator('[data-asset="'+id+'"]').click();assert.equal(await page.locator('#galleryWorkKey').inputValue(),'AURA-'+id.toUpperCase());await page.locator('#galleryWorkKeyVerify').click();await page.locator('#registryResult').getByText('BOT автор',{exact:false}).waitFor();assert.equal(await page.locator('#registryModeration').textContent(),'Статус модерации: Отклонено');await page.locator('#closeModal').click();await page.locator('#sellSaved').click();
  await page.locator('#creatorAssetToggle').waitFor();await page.locator('#creatorAssetToggle img:not([hidden])').waitFor();await page.locator('#creatorAssetToggle').click();await page.locator('[data-creator-choice="'+id+'"] img:not([hidden])').waitFor();await page.locator('#creatorRights').check();await page.locator('#creatorAssetSearch').fill('BOT второй');await page.locator('[data-creator-choice="'+variant+'"] img:not([hidden])').waitFor();await page.locator('[data-creator-choice="'+variant+'"]').click();assert.equal(await page.locator('#creatorTitle').inputValue(),'BOT второй стикер');assert(!(await page.locator('#creatorRights').isChecked()));await page.locator('#creatorAssetToggle').click();await page.locator('#creatorAssetSearch').fill('AURA-'+id.toUpperCase());await page.locator('[data-creator-choice="'+id+'"]').click();assert.equal(await page.locator('#creatorAsset').inputValue(),id);assert.equal(await page.locator('#creatorTitle').inputValue(),'Тестовый стикер');
  await page.locator('#creatorTitle').fill('BOT Стикер автора');
  await page.locator('#creatorSaveDraft').click();assert(!postCalls.includes('/api/creator/draft'));
  await page.locator('#creatorRights').check();await page.locator('#creatorSaveDraft').click();
  await page.getByText('BOT Стикер автора',{exact:true}).waitFor();assert(postCalls.includes('/api/creator/draft'));
  assert(!postCalls.includes('/api/billing/create-invoice'));assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));
  console.log('PASS market purchase UX: direct checkout, receipt, duplicate guard, selected artwork and rights');await ctx.close();
 }
 // Moderator sees technical evidence, cannot approve blocked/own work; reviewed items can be revoked with a reason.
 {
  const {ctx,page,errors,calls,postCalls,noOverflow}=await setup(browser,320,568);
  await page.locator('[data-tab="profile"]').click();await page.locator('#adminOpen').click();await page.locator('#adminProducts').click();
  const disputed=page.locator('[data-mod-card="'+variant+'"]'),blocked=page.locator('[data-mod-card="'+pid+'"]'),own=page.locator('[data-mod-card="'+id+'"]');
  await disputed.waitFor();assert.equal(await disputed.locator('[data-technical-label]').textContent(),'Нужна ручная проверка');
  assert(await disputed.getByText('Найдена визуально похожая работа.',{exact:true}).isVisible());
  const match=disputed.locator('[data-mod-matches]');assert(await match.getByText('BOT совпавшая работа',{exact:true}).isVisible());await match.locator('img[src^="blob:"]').waitFor();
  assert(calls.includes('/api/market/'+other+'/image'));
  assert.equal(await blocked.locator('[data-review="yes"]').count(),0);assert(await blocked.getByText('Одобрение заблокировано',{exact:true}).isVisible());
  assert.equal(await own.locator('[data-review]').count(),0);assert(await own.getByText('Ваша работа. Нужен независимый модератор.',{exact:true}).isVisible());
  const reviewPath='/api/moderation/'+variant+'/review';
  await disputed.locator('[data-review="yes"]').click();assert(!postCalls.includes(reviewPath));
  await disputed.locator('textarea').fill('BOT сравнение проверено');await disputed.locator('[data-review="yes"]').click();
  await disputed.waitFor({state:'detached'});assert.equal(postCalls.filter(x=>x===reviewPath).length,1);
  await page.locator('#modApproved').click();await disputed.waitFor();assert.equal(await disputed.locator('[data-review="yes"]').count(),0);
  await disputed.locator('[data-review="no"]').click();assert.equal(postCalls.filter(x=>x===reviewPath).length,1);
  await disputed.locator('textarea').fill('BOT повторная проверка');page.once('dialog',d=>d.accept());await disputed.locator('[data-review="no"]').click();
  await disputed.waitFor({state:'detached'});assert.equal(postCalls.filter(x=>x===reviewPath).length,2);
  assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));
  console.log('PASS moderation evidence, blocked and own guard, reviewed decision and reason');await ctx.close();
 }
 // The test-only account can select a high-price tier without creating an invoice.
 {
   const {ctx,page,errors,postCalls,noOverflow}=await setup(browser,390,844,false,true);
   await page.locator('#testWalletTop').click();await page.locator('#testPriceTier').waitFor();
   await page.locator('#testPriceTier').selectOption('500');assert(await page.getByRole('button',{name:'Тест покупки · 99 T★'}).isVisible());
   await page.locator('#testPriceBuy').click();await page.locator('#testConfirm').click();
   await page.waitForFunction(()=>document.querySelector('#testWalletTop')?.textContent==='4901 T★');
   await page.locator('#testPriceTier').waitFor();assert(await page.getByText('Журнал тестовых операций',{exact:true}).isVisible());
   assert(await noOverflow());assert(!postCalls.includes('/api/billing/create-invoice'));
   await page.locator('#closeModal').click();await page.locator('[data-tab="profile"]').click();await page.locator('#adminOpen').click();await page.locator('#adminEconomy').click();
   await page.getByText('Нет операций в этой очереди.').waitFor();assert.equal(errors.length,0,errors.join('\n'));
   await page.locator('#closeModal').click();await page.locator('#adminOpen').click();await page.locator('#adminAntifraud').click();
   await page.getByText('Нет сигналов в этой очереди.').waitFor();await page.getByText('Фоновый мониторинг',{exact:true}).waitFor();await page.getByText('Журнал проверок',{exact:true}).click();await page.getByText(/Авто · Успешно, новых: 1 · обновлено: 1/).waitFor();await page.locator('#fraudScan').click();
   await page.getByText('Лайки: общий пригласивший').waitFor();await page.getByText('Максимум действий: 5 · 2027-01-01',{exact:true}).waitFor();await page.locator('#fraudPanel textarea').fill('BOT проверено');
   await page.locator('[data-fraud-decision="dismissed"]').click();await page.getByText('Нет сигналов в этой очереди.').waitFor();
   await page.locator('[data-fraud-tab="dismissed"]').click();await page.getByText('BOT проверено',{exact:true}).waitFor();
   assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));assert(postCalls.includes('/api/admin/antifraud/scan'));console.log('PASS antifraud scan and review');
   console.log('PASS test wallet dynamic tier and admin finance panel');await ctx.close();
 }
 {
   const {ctx,page,errors,calls,postCalls,invite,setFull,noOverflow}=await setup(browser,390,700,false,false,1,true);
   await page.getByText('Доступ по приглашению',{exact:true}).waitFor();
   assert(!calls.includes('/api/me'));assert(await page.locator('.nav').isHidden());
   await page.locator('#betaPolicyOpen').click();await page.getByText('Условия участия',{exact:true}).waitFor();assert.equal(await page.locator('#betaAccept').count(),0);
   await page.locator('#closeModal').click();setFull(true);await page.locator('#betaCheck').click();await page.getByText('Набор завершён. Новые заявки пока не принимаются.',{exact:true}).waitFor();assert.equal(await page.locator('#betaVolunteerApply').count(),0);setFull(false);await page.locator('#betaCheck').click();await page.locator('#betaVolunteerApply').click();assert(await page.locator('#volunteerSubmit').isDisabled());
   await page.locator('#volunteerPlatform').selectOption('android');await page.locator('#volunteerAdult').check();await page.locator('#volunteerPrivacy').check();await page.locator('#volunteerSubmit').click();
   await page.getByText('Заявка принята. Ожидайте приглашения.',{exact:true}).waitFor();assert(await page.locator('.nav').isHidden());assert(postCalls.includes('/api/beta/apply'));
   await page.locator('#betaCheck').click();await page.getByText('Заявка принята. Ожидайте приглашения.',{exact:true}).waitFor();invite();await page.locator('#betaCheck').click();
   await page.getByText('Подтвердите участие',{exact:true}).waitFor();await page.locator('#betaPolicyOpen').click();
   await page.locator('#betaAccept').waitFor();assert(await page.locator('#betaAccept').isDisabled());
   await page.locator('#betaTerms').check();await page.locator('#betaPrivacy').check();assert(await page.locator('#betaAccept').isDisabled());await page.locator('#betaAdult').check();
   await page.locator('#betaAccept').click();await page.waitForFunction(()=>document.querySelector('#creditCount')?.textContent==='1 HD');
   assert(postCalls.includes('/api/beta/accept'));assert(await page.locator('.nav').isVisible());assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));await ctx.close();console.log('PASS closed beta waiting room and policy acknowledgement');
 }
 {
   const {ctx,page,errors,postCalls,noOverflow}=await setup(browser,320,568,false,false,1,true,'uk');
   await page.getByText('Доступ за запрошенням',{exact:true}).waitFor();
   assert.equal(await page.locator('html').getAttribute('lang'),'uk');
   await page.locator('#languageChoice').selectOption('en');
   await page.getByText('Invitation only',{exact:true}).waitFor();
   assert.equal(await page.locator('html').getAttribute('lang'),'en');
   assert(postCalls.includes('/api/preferences/language'));
   await page.locator('#betaCheck').click();await page.getByText('Invitation only',{exact:true}).waitFor();
   await page.reload();await page.getByText('Invitation only',{exact:true}).waitFor();
   assert(await page.getByText(/Interface translation is incomplete/).isVisible());assert(await page.locator('.nav').isHidden());
   assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));await ctx.close();
 }
 {
   const {ctx,page,errors,noOverflow}=await setup(browser,390,844,false,false,1,false,'en');
   await page.getByRole('heading',{name:'Studio',exact:true}).waitFor();
   await page.locator('[data-tab="profile"]').click();await page.locator('#languageChoice').selectOption('uk');
   await page.getByRole('heading',{name:'Профіль',exact:true}).waitFor();
   await page.locator('[data-tab="studio"]').click();await page.getByRole('heading',{name:'Студія',exact:true}).waitFor();
   assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));await ctx.close();console.log('PASS language selection, persistence and mobile navigation');
 }
 {
   const {ctx,page,errors,postCalls,noOverflow}=await setup(browser,390,844);
   await page.locator('[data-tab="feed"]').click();await page.locator('#homeSearch').fill('кот');await page.locator('#feedGrid').waitFor();assert.equal(await page.locator('#homeSearch').inputValue(),'кот','Home search survives feed refresh');const before=postCalls.length;
   await page.locator('#homeFind').click();await page.locator('#marketGrid').waitFor();
   assert.equal(await page.locator('#marketSearch').inputValue(),'кот');assert.equal(postCalls.length,before);assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));await ctx.close();console.log('PASS home discovery search');
 }
 {
   const {ctx,page,errors,noOverflow}=await setup(browser,390,844,false,false,1,false,"ru",[],"work_"+other);
   await page.locator('#shareWork').waitFor();assert(await page.locator('#modal').getByText('Тестовый стикер',{exact:true}).isVisible());
   assert(await noOverflow());assert.equal(errors.length,0,errors.join('\n'));await ctx.close();console.log('PASS exact work deep link');
 }
 {
   const {ctx,page,errors,calls,externalCalls}=await setup(browser,390,844,false,false,1,false,"ru",[],"",true);
   assert.equal(await page.locator('html').getAttribute('data-aura-environment'),'production');
   assert.equal(await page.locator('.brand-sub').textContent(),'Creative Studio');
   assert(calls.includes('/api/auth/session'),'Production auth stays on same origin');
   assert.equal(await page.locator('[data-ad-slot]').count(),0,'Demo ads must not appear in production');
   assert.equal(await page.evaluate(()=>auraStartLink('work','11111111-1111-4111-8111-111111111111')),'https://t.me/AuraIA27bot?start=work_11111111-1111-4111-8111-111111111111');
   assert.equal(externalCalls.length,0,externalCalls.join(','));
   assert.equal(errors.length,0,errors.join('\n'));await ctx.close();console.log('PASS production API origin, bot links and hidden demo ads');
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
