"""RetroToon: HTTP calendar and the single free Daily Reward form."""
import re
from html.parser import HTMLParser
from urllib.parse import urlencode,urljoin

from .retrotoon import ACTION, DONE, HOME, OFFER, POINTS, URL


def text(parts):
    return ' '.join(''.join(parts).split())


class Calendar(HTMLParser):
    def __init__(self,source,url):
        super().__init__()
        self.url=url
        self.stack=[]
        self.nodes=[]
        self.blocked=False
        self.feed(source)
        self.close()

    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        classes=(a.get('class') or '').split()
        if (tag=='base' or a.get('role')=='dialog' or a.get('type')=='password'
                or a.get('name') in ('captcha','imagestring') or 'cf-turnstile' in classes):
            self.blocked=True
        if tag=='br':
            self.handle_data(' ')
        if tag in ('area','base','br','col','embed','hr','img','link','meta','param','source','track','wbr'):
            return
        node={'tag':tag,'a':a,'classes':classes,'text':[],'parent':tuple(self.stack)}
        self.nodes.append(node)
        if tag!='input':
            self.stack.append(node)

    def handle_data(self,value):
        for n in self.stack:
            if n['tag'] in ('form','b','a') or n['classes']:
                n['text'].append(value)

    def handle_endtag(self,tag):
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i]['tag']==tag:
                del self.stack[i:]
                return

    def find(self,tag=None,cls=None,within=None):
        return [n for n in self.nodes if (not tag or n['tag']==tag) and (not cls or cls in n['classes'])
                and (not within or any(p is within for p in n['parent']))]

    def links(self):
        return [(n,urljoin(self.url,n['a'].get('href') or '')) for n in self.find('a')]

    def balance(self):
        if self.blocked or not any(u.split('?')[0]==urljoin(HOME,'/logout.php') for _,u in self.links()):
            return None
        wallets=[text(n['text']) for n,u in self.links()
                 if 'bonus-link' in n['classes'] and u==urljoin(HOME,'/bonus.php')]
        if len(wallets)==1 and re.fullmatch(r'Bonus:\s*(\d+|\d{1,3}(?:,\d{3})+)',wallets[0]):
            return int(wallets[0].split(':')[1].strip().replace(',',''))
        return None

    def card(self):
        cards=[c for c in self.find(cls='rt-form-card')
               if any(text(n['text'])=='🎁 Daily Reward' for n in self.find(cls='rt-section-head',within=c))]
        return cards[0] if len(cards)==1 else None

    def done(self):
        card=self.card()
        return (card is not None and any(DONE.fullmatch(text(n['text'])) for n in self.find('b',within=card))
                and not any(n['a'].get('name')=='claim' for n in self.find('input')))

    def free(self):
        card=self.card()
        if not card or self.blocked:
            return None
        forms=self.find('form',within=card)
        if len(forms)!=1:
            return None
        form=forms[0]
        a=form['a']
        if (a.get('method','').lower()!='post' or urljoin(URL,a.get('action') or '')!=URL or
                a.get('target') or 'onsubmit' in a or text(form['text'])):
            return None
        controls=[n['a'] for n in self.find(within=form) if n['tag'] in ('input','button','textarea','select','a')]
        if len(controls)!=2 or any(set(i)&{'form','disabled','onclick','formaction','formmethod','formtarget','formenctype'} for i in controls):
            return None
        token=[i.get('value') for i in controls if i.get('type')=='hidden' and i.get('name')=='csrf_token']
        claim=[i for i in controls if i.get('type')=='submit' and i.get('name')=='claim' and i.get('value')==ACTION]
        if len(claim)==len(token)==1 and token[0]:
            return urlencode({'csrf_token':token[0],'claim':ACTION}).encode()
        return None


class Retro:
    def __init__(self,client):
        self.client=client
        self.body=None

    def read(self):
        home=Calendar(self.client.request('/index.php'),HOME)
        balance=home.balance()
        if balance is None:
            return {'status':'unknown'}
        actions=[n for n,url in home.links() if url==URL and text(n['text'])=='Claim it now!']
        offer=len(actions)==1 and any('rt-banner--warning' in p['classes'] and OFFER.search(text(p['text']))
                                     for p in actions[0]['parent'])
        if not offer and not any(url==URL and text(n['text'])=='Attendance' for n,url in home.links()):
            return {'status':'unknown'}
        page=Calendar(self.client.request('/attendance.php'),URL)
        if page.balance()!=balance:
            return {'status':'unknown'}
        if page.done():
            return dict(status='claimed',balance=balance)
        if offer:
            self.body=page.free()
            if self.body:
                return dict(status='available',balance=balance)
        return {'status':'unknown'}

    def claim(self,post):
        if not self.body:
            return {'status':'unknown'}
        body,self.body=self.body,None
        response=Calendar(post('/attendance.php',body),URL)
        amounts=[m[1] for n in response.find(cls='rt-banner--success')
                 if (m:=POINTS.fullmatch(text(n['text'])))]
        after=self.read()
        if after['status']=='claimed' and len(amounts)==1:
            after['amount']=int(amounts[0].replace(',',''))
        return after
