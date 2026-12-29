// The mt76 radios deliver raw samples, this makes a spectrum of them. The layout of a record is
// in drivers/net/wireless/mediatek/mt76/mt7915/spectral.h, all fields are big endian.
const IQ_DF=.3125,IQ_TYPE=0x80,IQ_HEAD=28;
// dBm of a sample with the power 1. The driver does not report the receive gain, so this is an
// estimate: it puts the noise seen on quiet channels at -113 dBm per bin.
const IQ_LEVEL={2:-129,5:-122};
const fftPlans={};

function fftPlan(n){
 if(fftPlans[n])return fftPlans[n];
 const p={n,win:new Float64Array(n),norm:0,cos:new Float64Array(n/2),sin:new Float64Array(n/2),rev:new Uint16Array(n),re:new Float64Array(n),im:new Float64Array(n)};
 for(let i=0,j=0;i<n;i++){
  p.win[i]=.5-.5*Math.cos(2*Math.PI*i/n);p.norm+=p.win[i]**2;p.rev[i]=j;
  let bit=n>>1;for(;j&bit;bit>>=1)j^=bit;j|=bit}
 for(let i=0;i<n/2;i++){p.cos[i]=Math.cos(2*Math.PI*i/n);p.sin[i]=-Math.sin(2*Math.PI*i/n)}
 return fftPlans[n]=p;
}
// re and im hold the input in bit reversed order
function fft({n,cos,sin,re,im}){
 for(let half=1;half<n;half*=2)for(let k=0,step=n/2/half;k<half;k++){const c=cos[k*step],s=sin[k*step];
  for(let a=k;a<n;a+=2*half){const b=a+half,x=re[b]*c-im[b]*s,y=re[b]*s+im[b]*c;re[b]=re[a]-x;im[b]=im[a]-y;re[a]+=x;im[a]+=y}}
}
// Returns the frequency of bin 0, the number of FFTs, and their sum and maximum in mW per bin
function decodeIq(buf,at=0){
 const d=new DataView(buf,at),len=d.byteLength;
 if(len<IQ_HEAD+8||d.getUint8(0)!==IQ_TYPE||d.getUint16(1)!==len-3)return null;
 const width=d.getUint8(3),freq=d.getUint16(4),centre=d.getUint16(6),seq=d.getUint32(16),
  rate=d.getUint16(14)||2*width, // the first version of the driver left it 0
  size=Math.round(rate/IQ_DF),n=Math.round(width/IQ_DF),count=(len-IQ_HEAD)>>2,level=IQ_LEVEL[freq/1000|0];
 if(!level||!n||n>size||size>count||size&size-1)return null;
 const p=fftPlan(size),{win,rev,re,im}=p,sum=new Float64Array(n),peak=new Float64Array(n);
 // the samples cover more than the channel, but the receive filter cuts that off
 const first=size-n/2,k=10**(level/10)/(size*p.norm);let rows=0;
 for(let o=0;o+size<=count;o+=size/2,rows++){
  for(let i=0,b=IQ_HEAD+4*o;i<size;i++,b+=4){const r=rev[i],w=win[i];re[r]=w*d.getInt16(b);im[r]=w*d.getInt16(b+2)}
  fft(p);
  for(let i=0;i<n;i++){const b=(first+i)%size,mw=(re[b]*re[b]+im[b]*im[b])*k;sum[i]+=mw;if(mw>peak[i])peak[i]=mw}
 }
 return{start:centre-width/2,seq,rows,sum,peak};
}
