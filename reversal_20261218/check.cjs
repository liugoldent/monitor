const fs=require('fs'),assert=require('assert')
const times=['08:46','08:47','15:01','15:02']
let out=[['策略','區間','反轉進場','已平倉','勝','平','敗','勝率','95%下限','95%上限','毛利','毛損','PF','已實現','平均','最大單筆虧損','扣除最大贏單後合計','平倉最大回撤','最長連敗','單邊口數','期末持倉','未實現','合計','每趟成本100後已實現','僅該列加碼後全期策略平倉最大回撤','每趟成本100後勝率']]
let detail=[['策略','編號','進場日期','進場時間','方向','進價','出場日期','出場時間','出價','單口損益']]
function dd(ps){let s=0,h=0,d=0;for(let p of ps){s+=p;h=Math.max(h,s);d=Math.max(d,h-s)}return d}
const sum=a=>a.reduce((x,y)=>x+y,0), pct=x=>(100*x).toFixed(1)+'%'
for(let f of ['h2','h3']){
let a=fs.readFileSync(process.env.USERPROFILE+'/Downloads/'+f+'.csv','utf8').trim().split(/\r?\n/).slice(1).map(l=>l.replaceAll('"','').split(','))
let all=[],cum=0
for(let i=0;i<a.length;i+=2){
let x=a[i],y=a[i+1],z=a[i-1],t=x[5].slice(0,5),dir=x[2]=='Entry Long'?1:-1
assert(x[0]==y[0]&&x[0]==i/2+1&&x[7]==1&&x[5].endsWith(':00')&&+x[6]>0)
let rev=z&&z.slice(4,7).join()==x.slice(4,7).join()&&z[2].slice(5)!=x[2].slice(6)
let p=null
if(y[2]){
p=(y[6]-x[6])*dir*10;cum+=p
assert(y[2]==x[2].replace('Entry','Exit')&&y[7]==1&&+y[6]>0&&p==x[8]&&p==y[8]&&cum==y[10]&&y[4]+y[5]<='2026/12/1813:45:00')
}else assert(i==a.length-2&&y[1]==0)
all.push({rev,t,p,dir,date:x[4]})
if(rev&&times.includes(t))detail.push([f,x[0],x[4],x[5],dir==1?'多':'空',x[6],...(p===null?['','','','未平倉']:[y[4],y[5],y[6],p])])
}
let r=all.filter(x=>x.rev),base=all.filter(x=>x.p!==null)
console.log(f,cum,dd(base.map(x=>x.p)))
function stats(label,b,period='全期'){
if(!b.length)return;let ps=b.filter(x=>x.p!==null).map(x=>x.p),n=ps.length,w=ps.filter(x=>x>0),l=ps.filter(x=>x<0),g=sum(w),loss=-sum(l),s=sum(ps),end=sum(b.filter(x=>x.p===null).map(x=>x.dir))
assert(g-loss==s&&b.length==n+Math.abs(end))
let k=0,m=0;for(let p of ps){k=p<0?k+1:0;m=Math.max(k,m)}
let q=w.length/n,z=1.96,h=1+z*z/n,c=(q+z*z/(2*n))/h,e=z*Math.sqrt((q*(1-q)+z*z/(4*n))/n)/h
let row=[f,period,label,n,w.length,n-w.length-l.length,l.length,...(n?[pct(q),pct(c-e),pct(c+e)]:['','','']),g,loss,loss?(g/loss).toFixed(2):'',s,n?(s/n).toFixed(1):'',Math.min(...ps,0),s-Math.max(...ps,0),dd(ps),m,n*2+Math.abs(end),end,end?'未知':0,end?'未知':s,s-100*n,dd(base.map(x=>x.p*(label!='原策略全交易'&&b.includes(x)?2:1))),n?pct(ps.filter(p=>p>100).length/n):'']
out.push(row);if(period=='全期'||n)console.log(row.join(' '))
}
stats('原策略全交易',all);stats('所有反轉',r);stats('其他反轉',r.filter(x=>!times.includes(x.t)))
for(let [label,ts] of [...times.map(t=>[t,[t]]),['早盤',times.slice(0,2)],['夜盤',times.slice(2)],['四時點',times]]){
let b=r.filter(x=>ts.includes(x.t));stats(label,b)
for(let year of ['2024','2025','2026'])stats(label,b.filter(x=>x.date.startsWith(year)),year)
}
}
for(let [file,data] of [['summary',out],['trades',detail]])fs.writeFileSync(__dirname+'/'+file+'.csv','\ufeff'+data.map(r=>r.join(',')).join('\r\n'))

