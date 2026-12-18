// previs.cpp - C++ software-rendered animatic. Writes raw rgb24 frames to stdout.
// Usage: previs [key=value ...] | ffmpeg -f rawvideo -pix_fmt rgb24 -s WxH -r FPS -i - out.mp4
// Keys (all tunable = the "amend the previs, not the video" step): w h fps secs
//   robot=RRGGBB sky=RRGGBB ground=RRGGBB dishes=N dolly=PX_PER_SEC lasers_at=SEC (0=off) seed=N
#include <cstdio>
#ifdef _WIN32
#include <io.h>
#include <fcntl.h>
#endif
#include <cstdlib>
#include <cerrno>
#include <cmath>
#include <cstring>
#include <string>
#include <map>
#include <vector>
#include <algorithm>
static int ckint(const char*s){char*e=nullptr;errno=0;long v=strtol(s,&e,10);if(e==s||*e||errno==ERANGE||v<INT_MIN||v>INT_MAX)return -1;return (int)v;}
using namespace std;
struct V{float r,g,b;};
static V hex(const string&s){unsigned v=strtoul(s.c_str(),0,16);return{((v>>16)&255)/255.f,((v>>8)&255)/255.f,(v&255)/255.f};}
static V mix(V a,V b,float t){t=max(0.f,min(1.f,t));return{a.r+(b.r-a.r)*t,a.g+(b.g-a.g)*t,a.b+(b.b-a.b)*t};}
static float sdBox(float px,float py,float cx,float cy,float hx,float hy,float rd){float dx=fabsf(px-cx)-hx+rd,dy=fabsf(py-cy)-hy+rd;return hypotf(max(dx,0.f),max(dy,0.f))+min(max(dx,dy),0.f)-rd;}
static float sdCirc(float px,float py,float cx,float cy,float r){return hypotf(px-cx,py-cy)-r;}
static float cov(float d){return max(0.f,min(1.f,0.5f-d));} // 1px AA
int main(int argc,char**argv){
#ifdef _WIN32
  _setmode(_fileno(stdin),_O_BINARY);_setmode(_fileno(stdout),_O_BINARY);
#endif
  map<string,string> o={{"w","640"},{"h","360"},{"fps","24"},{"secs","6"},{"robot","ff7a1a"},{"sky","1b1030"},{"ground","6b3a2a"},{"dishes","7"},{"dolly","40"},{"lasers_at","0"},{"seed","7"}};
  for(int i=1;i<argc;i++){string a=argv[i];auto p=a.find('=');if(p!=string::npos)o[a.substr(0,p)]=a.substr(p+1);}
  int W=ckint(o["w"].c_str()),H=ckint(o["h"].c_str()),FPS=ckint(o["fps"].c_str());float S=atof(o["secs"].c_str());
  if(W<1||W>8192||H<1||H>8192||FPS<1||FPS>240||!(S>0)||S>3600){fprintf(stderr,"previs: bad w/h/fps/secs (w,h 1..8192, fps 1..240, secs 0..3600)\n");return 2;}
  int N=(int)(S*FPS);if(N<1){fprintf(stderr,"previs: secs*fps must give at least 1 frame\n");return 2;}
  int nd=ckint(o["dishes"].c_str());
  if(nd<0||nd>1000){fprintf(stderr,"previs: dishes 0..1000\n");return 2;}float dolly=atof(o["dolly"].c_str()),las=atof(o["lasers_at"].c_str());
  V cR=hex(o["robot"]),cS=hex(o["sky"]),cG=hex(o["ground"]);{char*se=nullptr;errno=0;long sv=strtol(o["seed"].c_str(),&se,10);if(se==o["seed"].c_str()||*se||errno==ERANGE||sv<0||sv>INT_MAX){fprintf(stderr,"previs: bad seed\n");return 2;}srand((unsigned)sv);}
  vector<float> dx(nd),dh(nd);for(int i=0;i<nd;i++){dx[i]=150.f+i*210.f;dh[i]=34.f+rand()%24;}
  float horizon=H*0.62f;vector<unsigned char> fb((size_t)W*(size_t)H*3);
  fprintf(stderr,"previs: %dx%d @%d, %d frames\n",W,H,FPS,N);
  for(int f=0;f<N;f++){
    float t=(float)f/FPS,cam=dolly*t;
    // robot walks right slowly in world space, bobbing; camera follows w/ lag
    float rx=W*0.35f+cam*0.85f-cam+ (t*14.f), ry=horizon+38.f+sinf(t*7.f)*2.f;
    float dishUp=min(1.f,max(0.f,(t-S*0.4f)/(S*0.2f)))*0.9f; // dishes tilt up mid-clip
    for(int y=0;y<H;y++)for(int x=0;x<W;x++){
      V c; if(y<horizon){c=mix(cS,{0.85f,0.45f,0.4f},powf((float)y/horizon,3.f));
        // stars + planet
        unsigned h=(unsigned)(x*73856093u^y*19349663u);if((h%997)==0&&y<horizon*0.7f)c=mix(c,{1,1,1},0.9f);
        c=mix(c,{0.5f,0.55f,0.8f},cov(sdCirc(x,y,W*0.78f-cam*0.05f,horizon*0.35f,34.f))*0.85f);
      } else {c=mix(cG,{cG.r*0.5f,cG.g*0.5f,cG.b*0.5f},(y-horizon)/(H-horizon));}
      float wx=x+cam; // world x
      for(int i=0;i<nd;i++){float sx=dx[i]-cam,base=horizon+22.f,top=base-dh[i];
        float sd=sdBox(x,y,sx,(base+top)/2,2.5f,dh[i]/2,1.f);c=mix(c,{0.55f,0.55f,0.6f},cov(sd));
        float ang=dishUp*0.9f; // tilt: ellipse bowl
        float ex=(x-sx)*cosf(ang)+(y-top)*sinf(ang),ey=-(x-sx)*sinf(ang)+(y-top)*cosf(ang);
        float de=hypotf(ex/16.f,ey/6.f)-1.f;c=mix(c,{0.85f,0.87f,0.9f},cov(de*6.f));
        if(las>0&&t>las+i*0.12f){float tt=t-las-i*0.12f;float bx=sx+sinf(ang)*-6.f;float len=min(1.f,tt*2.f)*(top);
          float bd=fabsf(x-bx)-1.5f;if(y<top&&y>top-len)c=mix(c,{1,0.2f,0.25f},cov(bd)*0.95f);} }
      (void)wx;
      // robot: body, head, eye, legs
      c=mix(c,cR,cov(sdBox(x,y,rx,ry-14.f,15.f,15.f,5.f)));
      c=mix(c,{cR.r*0.85f,cR.g*0.85f,cR.b*0.85f},cov(sdBox(x,y,rx+2.f,ry-38.f,10.f,8.f,4.f)));
      c=mix(c,{0.1f,0.9f,1.f},cov(sdCirc(x,y,rx+7.f,ry-39.f,2.8f)));
      c=mix(c,{0.2f,0.2f,0.22f},cov(sdBox(x,y,rx-7.f+sinf(t*9.f)*3.f,ry+3.f,3.f,5.f,1.f)));
      c=mix(c,{0.2f,0.2f,0.22f},cov(sdBox(x,y,rx+7.f-sinf(t*9.f)*3.f,ry+3.f,3.f,5.f,1.f)));
      unsigned char*p=&fb[((size_t)y*W+x)*3];p[0]=(unsigned char)(max(0.f,min(1.f,c.r))*255);p[1]=(unsigned char)(max(0.f,min(1.f,c.g))*255);p[2]=(unsigned char)(max(0.f,min(1.f,c.b))*255);
    }
    fwrite(fb.data(),1,fb.size(),stdout);
  }
  return 0;}
