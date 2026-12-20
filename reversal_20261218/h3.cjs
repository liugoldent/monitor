const fs=require('fs'),assert=require('assert')
const read=p=>fs.readFileSync(p,'utf8').trim().split(/\r?\n/).slice(1)
let a=read(process.env.USERPROFILE+'/Downloads/h3.csv').map(l=>l.replaceAll('"','').split(','))
let days=new Map()
for(let i=2;i<a.length;i+=2){
let x=a[i],z=a[i-1],d=x[4].replaceAll('/','-')
if(!['08:46:00','08:47:00'].includes(x[5])||d>'2026-12-18')continue
assert(x[2].startsWith('Entry')&&z[2].startsWith('Exit')&&x[2].slice(6)!=z[2].slice(5)&&x.slice(4,7).join()==z.slice(4,7).join()&&!days.has(d))
days.set(d,{d,t:x[5],s:x[2]=='Entry Long'?1:-1,b:{}})
}
for(let l of read('backend-futures-py/tv_doc/webhook_data_1min.csv')){
let [r,sym,tf,ts,o,h,lo,c]=l.split(','),[d,t]=ts.split(' '),x=days.get(d)
if(!x||sym!='MXF1!'||tf!='1'||t<'08:47:00'||t>'13:44:00'||r<ts||r>'2026-12-18 14:00:00')continue
assert(+lo>0&&+lo<=+o&&+o<=+h&&+c>0)
let k=t.slice(0,5)
if(!x.b[k]||x.b[k].r>r)x.b[k]={r,o:+o}
}
let g=[...days.values()].filter(x=>x.d>'2026-04-29')
console.log(days.size,g.length,g.filter(x=>!x.b['09:00']).map(x=>x.d))
let rows=[['進場','出場','方向','筆數','勝','平','敗','勝率%','平均點','中位點','毛利點','毛損點','PF','已實現點','平倉回撤點','最差點','最佳點','扣最大贏單後點數','單邊口數','期末倉','未實現點','總點','每趟扣2點後合計','前23日勝數','後23日勝數']],tr=[['日期','轉向時間','方向','進場','出場','進價','出價','順向點數']]
let sum=p=>p.reduce((a,b)=>a+b,0),win=p=>p.filter(v=>v>0).length
for(let start of ['09:00','09:01'])for(let end of ['09:05','09:10','09:15','09:30','09:45','10:00','10:30','11:00','11:30','12:00','12:30','13:00','13:15','13:25','13:40'])for(let side of [0,1,-1]){
let p=[],first=[],last=[]
g.forEach(({b,d,s,t},i)=>{
if(side&&s!=side)return
let u=b[start]?.o,v=b[end]?.o,y=(v-u)*s
if(!side)tr.push([d,t,s==1?'多':'空',start,end,u,v,isFinite(y)?y:'缺行情'])
if(!isFinite(y))return
p.push(y);(i<23?first:last).push(y)
})
let n=p.length,w=win(p),l=win(p.map(x=>-x)),gp=sum(p.filter(x=>x>0)),gl=gp-sum(p),h=0,m=0,r=0
for(let y of p){r+=y;h=Math.max(h,r);m=Math.max(m,h-r)}
assert(gp-gl==r)
p.sort((a,b)=>a-b)
let row=[start,end,side==0?'全':side==1?'多':'空',n,w,n-w-l,l,(100*w/n).toFixed(1),(r/n).toFixed(1),(p[Math.floor(n/2)]+p[Math.floor((n-1)/2)])/2,gp,gl,(gp/gl).toFixed(2),r,m,p[0],p.at(-1),r-p.at(-1),2*n,0,0,r,r-2*n,win(first),win(last)]
rows.push(row)
if(!side&&start=='09:00')console.log(row.join(' '))
}
for(let [name,data] of [['summary',rows],['trades',tr]])fs.writeFileSync(__dirname+'/h3_0900_'+name+'.csv','\ufeff'+data.map(r=>r.join(',')).join('\r\n'))
