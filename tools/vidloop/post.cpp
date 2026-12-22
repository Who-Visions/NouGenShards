// post.cpp - C++ post "renderer": raw rgb24 stdin -> raw rgb24 stdout, targeted edit, no video model.
// Ops (pick one):  recolor hue_from=DEG hue_tol=DEG hue_to=DEG [sat_min=0.35] [val_min=0.2] [feather=15] [t0=SEC t1=SEC]
//                  portal cx=PX cy=PX r=PX color=RRGGBB t0=SEC t1=SEC     (additive swirl glow overlay)
// Common: w h fps. Masking is hue/sat/value-keyed with soft edges so lit windows etc can be excluded via sat_min/val_min/box.
//         box=x0,y0,x1,y1 restricts the op to a region (tracked-region fix, e.g. a misspelled word).
#include <cstdio>
#ifdef _WIN32
#include <io.h>
#include <fcntl.h>
#endif
#include <cstdlib>
#include <cerrno>
#include <cmath>
#include <string>
#include <map>
#include <vector>
#include <algorithm>
static int ckint(const char*s){char*e=nullptr;errno=0;long v=strtol(s,&e,10);if(e==s||*e||errno==ERANGE||v<INT_MIN||v>INT_MAX)return -1;return (int)v;}
using namespace std;
static void rgb2hsv(float r,float g,float b,float&h,float&s,float&v){float mx=max(r,max(g,b)),mn=min(r,min(g,b)),d=mx-mn;v=mx;s=mx>0?d/mx:0;if(d<1e-6f){h=0;return;}
 if(mx==r)h=60.f*fmodf((g-b)/d+6.f,6.f);else if(mx==g)h=60.f*((b-r)/d+2.f);else h=60.f*((r-g)/d+4.f);}
static void hsv2rgb(float h,float s,float v,float&r,float&g,float&b){h=fmodf(h+360.f,360.f);float c=v*s,x=c*(1-fabsf(fmodf(h/60.f,2.f)-1)),m=v-c,R=0,G=0,B=0;
 if(h<60){R=c;G=x;}else if(h<120){R=x;G=c;}else if(h<180){G=c;B=x;}else if(h<240){G=x;B=c;}else if(h<300){R=x;B=c;}else{R=c;B=x;}r=R+m;g=G+m;b=B+m;}
static float hd(float a,float b){float d=fabsf(fmodf(a-b+540.f,360.f)-180.f);return d;}
int main(int argc,char**argv){
#ifdef _WIN32
  _setmode(_fileno(stdin),_O_BINARY);_setmode(_fileno(stdout),_O_BINARY);
#endif
  map<string,string> o={{"w","640"},{"h","360"},{"fps","24"},{"op","recolor"},{"hue_from","28"},{"hue_tol","22"},{"hue_to","215"},{"sat_min","0.35"},{"val_min","0.2"},{"feather","15"},{"t0","0"},{"t1","1e9"},{"box",""},{"cx","320"},{"cy","180"},{"r","60"},{"color","2a7bff"}};
  for(int i=1;i<argc;i++){string a=argv[i];auto p=a.find('=');if(p!=string::npos)o[a.substr(0,p)]=a.substr(p+1);}
  int W=ckint(o["w"].c_str()),H=ckint(o["h"].c_str());float fps=atof(o["fps"].c_str());
  if(W<1||W>8192||H<1||H>8192||!(fps>0)||fps>1000){fprintf(stderr,"post: bad w/h/fps (w,h 1..8192)\n");return 2;}
  float hf=atof(o["hue_from"].c_str()),ht=atof(o["hue_tol"].c_str()),hto=atof(o["hue_to"].c_str()),smin=atof(o["sat_min"].c_str()),vmin=atof(o["val_min"].c_str()),fe=atof(o["feather"].c_str());
  float t0=atof(o["t0"].c_str()),t1=atof(o["t1"].c_str()),cx=atof(o["cx"].c_str()),cy=atof(o["cy"].c_str()),R=atof(o["r"].c_str());
  int bx0=0,by0=0,bx1=W,by1=H;if(!o["box"].empty())sscanf(o["box"].c_str(),"%d,%d,%d,%d",&bx0,&by0,&bx1,&by1);
  unsigned cc=strtoul(o["color"].c_str(),0,16);float pr=((cc>>16)&255)/255.f,pg=((cc>>8)&255)/255.f,pb=(cc&255)/255.f;
  bool portal=o["op"]=="portal";vector<unsigned char> fb((size_t)W*(size_t)H*3);long n=0;
  while(fread(fb.data(),1,fb.size(),stdin)==fb.size()){float t=n/fps;n++;
    if(t>=t0&&t<=t1){
      for(int y=max(0,by0);y<min(H,by1);y++)for(int x=max(0,bx0);x<min(W,bx1);x++){unsigned char*p=&fb[((size_t)y*W+x)*3];float r=p[0]/255.f,g=p[1]/255.f,b=p[2]/255.f;
        if(!portal){float h,s,v;rgb2hsv(r,g,b,h,s,v);float dh=hd(h,hf);
          float mh=1.f-max(0.f,min(1.f,(dh-ht)/fe*1.f*(ht>0?1.f:1.f)/1.f)); if(dh<=ht)mh=1.f; else mh=max(0.f,1.f-(dh-ht)/fe);
          float ms=max(0.f,min(1.f,(s-smin)/0.1f)),mv=max(0.f,min(1.f,(v-vmin)/0.1f));float m=mh*ms*mv;
          if(m>0){float nh=h+(hto-hf);hsv2rgb(nh,s,v,r,g,b);float oR=p[0]/255.f,oG=p[1]/255.f,oB=p[2]/255.f;r=oR+(r-oR)*m;g=oG+(g-oG)*m;b=oB+(b-oB)*m;}
        } else {float dx=x-cx,dy=y-cy,d=hypotf(dx,dy),a=atan2f(dy,dx);float k=t1>t0?(t-t0)/(t1-t0):1.f;float rad=R*min(1.f,k*3.f);
          float ring=expf(-powf((d-rad)/(rad*0.18f+1.f),2.f)),swirl=0.5f+0.5f*sinf(a*3.f+d*0.12f-t*10.f),core=expf(-powf(d/(rad*0.6f+1.f),2.f));
          float I=(ring*(0.6f+0.4f*swirl)+core*0.7f)*min(1.f,k*4.f);r+=pr*I;g+=pg*I;b+=pb*I;r=min(r,1.f);g=min(g,1.f);b=min(b,1.f);}
        p[0]=(unsigned char)(max(0.f,min(1.f,r))*255);p[1]=(unsigned char)(max(0.f,min(1.f,g))*255);p[2]=(unsigned char)(max(0.f,min(1.f,b))*255);}
    }
    fwrite(fb.data(),1,fb.size(),stdout);}
  return 0;}
