"""Direct HTTPS for the four NexusPHP attendance flows. No script execution or redirect replay."""
import http.client
from html.parser import HTMLParser
from http.cookies import SimpleCookie
import re
import time
from urllib.parse import urlencode,urljoin,urlsplit

from .nas import HOMES
from .nexus import _label
from .recognize import recognize

DIRECT={'lunacd','ptsbao','novahd','lemonhd'}


class Page(HTMLParser):
    def __init__(self,home,html):
        super().__init__()
        self.home=home
        self.entry=urljoin(home,'/attendance.php')
        self.logout=False
        self.links=[]
        self.anchor=None
        self.blocked=False
        self.dialog=False
        self.forms=[]
        self.form=None
        self.stack=[]
        self.feed(html)
        self.close()

    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        parents=[v for _,v in self.stack]
        if tag not in ('area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'):
            self.stack.append((tag,a))
        if tag=='a':
            href=urljoin(self.home,a.get('href') or '')
            if href.split('?')[0]==urljoin(self.home,'/logout.php'):
                self.logout=True
            if urlsplit(href).path=='/attendance.php':
                parent=parents[-1] if parents else {}
                classes=(parent.get('class') or '').split()
                if (self.home!=HOMES['novahd'] and 'medium' in classes and any(p.get('id')=='info_block' for p in parents) or
                    self.home==HOMES['novahd'] and 'nova-userbar-links' in classes and any('nova-userbar-top' in (p.get('class') or '').split() for p in parents)):
                    if (href!=self.entry or 'onclick' in a or 'download' in a or
                            a.get('target') not in (None,'','_self')):
                        self.blocked=True
                    self.anchor=[]
                    self.links.append(self.anchor)
        # NovaHD includes the news panel template even when no dialog is displayed.
        news=(self.home==HOMES['novahd'] and 'nova-news-modal-card' in (a.get('class') or '').split()
              and parents and 'nova-news-modal' in (parents[-1].get('class') or '').split())
        if a.get('role')=='dialog' and not news:
            self.dialog=True
        if tag=='base' or a.get('type')=='password' or 'cf-turnstile' in (a.get('class') or ''):
            self.blocked=True
        if tag=='form':
            self.form={'meta':a,'text':[],'inputs':[],'images':[],'extra':False}
            self.forms.append(self.form)
        elif self.form:
            if tag=='img':
                self.form['images'].append(a)
            if tag=='input':
                self.form['inputs'].append(a)
            if tag in ('a','button','select','textarea','iframe'):
                self.form['extra']=True

    def handle_endtag(self,tag):
        if tag=='a':
            self.anchor=None
        if tag=='form':
            self.form=None
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0]==tag:
                del self.stack[i:]
                break

    def handle_data(self,text):
        if self.anchor is not None:
            self.anchor.append(text)
        if self.form:
            self.form['text'].append(text)

    def state(self):
        if not self.logout:
            return {'status':'login'}
        if self.blocked or len(self.links)!=1:
            return {'status':'unknown'}
        result=_label(''.join(self.links[0]))
        if result.status=='claimed' and result.amount:
            return dict(status='claimed',amount=result.amount)
        if self.dialog:
            return {'status':'unknown'}
        return {'status':result.status}

    def free_form(self):
        candidates=[f for f in self.forms if any(i.get('name')=='imagestring' for i in f['inputs'])]
        if len(candidates)!=1 or self.state()['status']!='available':
            return None
        f=candidates[0]
        a=f['meta']
        text=' '.join(' '.join(f['text']).split())
        if (f['extra'] or text!='Security Image: Security Code:' or a.get('method','').lower()!='post' or
                urljoin(self.entry,a.get('action') or '')!=self.entry or a.get('target') not in (None,'','_self') or
                'onsubmit' in a or len(f['images'])!=1):
            return None
        image=f['images'][0]
        url=urljoin(self.entry,image.get('src',''))
        if url.split('?')[0]!=urljoin(self.home,'/image.php') or image.get('alt')!='CAPTCHA':
            return None
        inputs=f['inputs']
        fields=[v for v in inputs if v.get('type')!='hidden']
        if (len(fields)!=2 or fields[0].get('name')!='imagestring' or fields[0].get('type')!='text' or
                fields[0].get('value') or fields[1].get('type')!='submit' or fields[1].get('value')!='Check in now'
                or fields[1].get('name') or any(set(i)&{'disabled','readonly','onclick','form','formaction','formmethod','formtarget'} for i in fields)):
            return None
        hidden={}
        for item in inputs:
            if item.get('type')!='hidden':
                continue
            key=item.get('name')
            if key not in ('imagehash','_token','csrf_token','csrf') or key in hidden:
                return None
            hidden[key]=item.get('value','')
        return url,hidden


class Client:
    def __init__(self,site,items):
        self.home=HOMES[site]
        self.host=urlsplit(self.home).hostname
        self.entry=urljoin(self.home,'/attendance.php')
        self.jar={c['name']:c['value'] for c in items if c['expires']==-1 or c['expires']>time.time()}

    def request(self,url,fields=None):
        if url not in (self.home,self.entry) and url.split('?')[0]!=urljoin(self.home,'/image.php'):
            raise ValueError('destination')
        if fields is not None and url!=self.entry:
            raise ValueError('form')
        parts=urlsplit(url)
        headers={'Cookie':'; '.join(k+'='+v for k,v in self.jar.items()),'Accept-Encoding':'identity',
                 'User-Agent':'Cola/0.3 (NAS attendance)','Referer':self.home if url==self.entry and fields is None else self.entry}
        if fields is not None:
            headers.update({'Content-Type':'application/x-www-form-urlencoded','Origin':'https://'+self.host})
        conn=http.client.HTTPSConnection(self.host,timeout=22)
        try:
            conn.request('POST' if fields is not None else 'GET',parts.path+('?'+parts.query if parts.query else ''),
                         urlencode(fields) if fields is not None else None,headers)
            response=conn.getresponse()
            for name,value in response.getheaders():
                if name.lower()=='set-cookie':
                    jar=SimpleCookie()
                    jar.load(value)
                    self.jar.update({k:v.value for k,v in jar.items()})
            if fields is not None:
                # Never follow the response redirect. Only the fresh home receipt counts.
                return None
            if response.status in (301,302,303,307,308) and '/login.php' in response.getheader('Location',''):
                return Page(self.home,'')
            if response.status!=200:
                raise ValueError('site response')
            data=response.read(3_000_001)
            if len(data)>3_000_000:
                raise ValueError('limit')
            if parts.path=='/image.php':
                return data
            return Page(self.home,data.decode('utf-8','replace'))
        finally:
            conn.close()


def check(nas,site,day,items,audit,continuation):
    client=Client(site,items)
    state=client.request(client.home).state()
    if audit or not nas.may_act(site,day):
        return state['status']
    def record(result,run=False):
        return nas.ledger.dispatch(dict(op='check',site=site,state=result,run=run))
    if state['status']!='available':
        if not continuation or state['status']=='claimed':
            record(state)
        return state['status']
    if continuation:
        if site!='lunacd':
            return 'locked'
    else:
        decision=record(state,True)
        if decision['action']!='claim':
            return decision['status']
    detail=None
    try:
        if nas.may_act(site,day):
            landing=client.request(client.entry)
            if site=='lunacd' and landing.state()['status']!='claimed':
                detail='challenge'
                form=landing.free_form()
                if form:
                    image,fields=form
                    detail='unclear'
                    code=recognize(client.request(image))
                    if code and nas.reserve_post(day):
                        detail=None
                        client.request(client.entry,dict(fields,imagestring=code))
    except Exception:
        pass
    try:
        after=client.request(client.home).state()
        if after['status']=='available' and not detail:
            time.sleep(3)
            after=client.request(client.home).state()
    except Exception:
        after={'status':'unknown'}
    if continuation:
        if after['status']=='claimed':
            record(after)
            return 'claimed'
        return detail or 'uncertain'
    result=nas.ledger.dispatch(dict(op='finish',site=site,ticket=decision['ticket'],state=after))['status']
    return detail if detail and result=='uncertain' else result
