import json, threading, hashlib, os
from pathlib import Path
from urllib.request import Request, build_opener, HTTPRedirectHandler, HTTPSHandler
from urllib.parse import urlencode, urljoin, urlsplit, unquote
from html.parser import HTMLParser
from xml.etree import ElementTree as ET
from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.core.audio import SoundLoader
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.image import Image
from kivy.uix.label import Label
from kivy.uix.textinput import TextInput
from kivy.uix.popup import Popup
from kivy.uix.slider import Slider
from kivy.uix.scrollview import ScrollView
from kivy.uix.gridlayout import GridLayout
from kivy.utils import platform
from kivy.metrics import dp
from kivy.core.clipboard import Clipboard
from own_books import copy_book, local_track, read_code, share_code

NL_SITE='http://www.librivox.nl/'
if platform=='android':
    import android_audio
    import certifi
    import ssl
    android_tls=ssl.create_default_context(cafile=certifi.where())

def read_library(path):
    data=path.read_bytes()
    try:state=json.loads(data)
    except UnicodeDecodeError:state=json.loads(data.decode('cp1252'))
    if not isinstance(state,dict):raise ValueError('Ongeldig bibliotheekbestand')
    for key in ('favorites','history','tracks','position','last_played'):
        if not isinstance(state.get(key,{}),dict):raise ValueError(f'Ongeldig veld: {key}')
    for key in ('shelf','bookmarks'):
        if not isinstance(state.get(key,[]),list):raise ValueError(f'Ongeldig veld: {key}')
    return state,data

def atomic_write(path,data):
    from tempfile import NamedTemporaryFile
    f=NamedTemporaryFile(dir=path.parent,delete=False)
    temp=Path(f.name)
    try:
        with f:
            f.write(data);f.flush();os.fsync(f.fileno())
        temp.replace(path)
    finally:temp.unlink(missing_ok=True)

def default_output_name():
    import ctypes as c
    device=default_audio_output()
    names=[]
    callback=c.WINFUNCTYPE(c.c_int,c.c_void_p,c.c_wchar_p,c.c_wchar_p,c.c_void_p)
    @callback
    def collect(guid,name,module,context):
        if guid and c.string_at(guid,16)==device:names.append(name)
        return 1
    c.windll.dsound.DirectSoundEnumerateW(collect,None)
    return next(iter(names),'Onbekend')

def default_audio_output():
    if os.name!='nt':return None
    import ctypes
    import uuid
    default=uuid.UUID('DEF00000-9C6D-47ED-AAF1-4DDA8F2B5C03').bytes_le
    device=ctypes.create_string_buffer(16)
    if ctypes.windll.dsound.GetDeviceID(default,device)==0:return device.raw
    return None

class WindowsMP3:
    def __init__(self, path):
        import ctypes
        self.api = ctypes.windll.winmm
        self.alias = 'librivox' + str(id(self))
        self.command(f'open "{path}" type mpegvideo alias {self.alias}')
        self.command(f'set {self.alias} time format milliseconds')
        self.length = float(self.command(f'status {self.alias} length')) / 1000

    def command(self, command):
        from ctypes import create_unicode_buffer
        result = create_unicode_buffer(256)
        error = self.api.mciSendStringW(command, result, len(result), None)
        if error:
            self.api.mciGetErrorStringW(error, result, len(result))
            raise RuntimeError(result.value)
        return result.value

    @property
    def state(self):
        return 'play' if self.command(f'status {self.alias} mode') == 'playing' else 'stop'

    def get_pos(self):
        return float(self.command(f'status {self.alias} position')) / 1000

    def set_volume(self, value):
        self.command(f'setaudio {self.alias} volume to {round(value * 1000)}')

    volume = property(fset=set_volume)

    def play(self):
        self.command(f'play {self.alias} from 0')

    def seek(self, position):
        self.command(f'play {self.alias} from {round(position * 1000)}')

    def stop(self):
        self.command(f'stop {self.alias}')

    def unload(self):
        self.command(f'close {self.alias}')

class SiteLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True); self.links=[]; self.current=None
        self.cover_titles={}
        self.chapters=[]
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='a' and a.get('href'):
            self.current=[a['href'],a.get('title','')]
            self.chapter_link='chapter-name' in a.get('class','').split()
        elif tag=='img' and self.current and a.get('src','').startswith('covers/'):
            title=(a.get('alt') or '').strip()
            if title:
                self.cover_titles[self.current[0]]=' '.join(title.split())
                self.current[1]+=' '+title
        elif tag in ('audio','source') and a.get('src'):
            self.links.append((a['src'],'Audio'))
    def handle_data(self,data):
        if self.current is not None:self.current[1]+=' '+data
    def handle_endtag(self,tag):
        if tag=='a' and self.current is not None:
            if self.chapter_link:self.chapters.append(tuple(self.current))
            self.links.append(tuple(self.current)); self.current=None

def allowed(url):
    p = urlsplit(url)
    host=p.hostname or ''
    return p.scheme in ('http', 'https') and (
        host in ('www.librivox.nl','librivox.org','www.librivox.org','archive.org')
        or host.endswith('.archive.org')
    )

class NLRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed(newurl):
            raise ValueError('Externe doorverwijzing geblokkeerd: '+newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def request(url):
    if not allowed(url): raise ValueError('Onbekende boek- of audiobron')
    handlers=[NLRedirect()]
    if platform=='android':handlers.append(HTTPSHandler(context=android_tls))
    return build_opener(*handlers).open(Request(url, headers={'User-Agent':'LibriVox-NL-Player/5.0'}), timeout=40)

class Player(App):
    icon = str(Path(__file__).with_name('app-icon.png'))

    def build(self):
        self.title='LibriVox NL V5'
        self.folder=Path(self.user_data_dir); self.folder.mkdir(parents=True,exist_ok=True)
        self.statefile=self.folder/'library_nl.json'
        self.backup=self.statefile.with_suffix('.bak')
        self.recovery_needed=False
        try:self.state,_=read_library(self.statefile)
        except FileNotFoundError:
            self.state={};self.recovery_needed=self.backup.exists()
        except (OSError,ValueError):
            self.state={};self.recovery_needed=True
        self.state.setdefault('favorites',{}); self.state.setdefault('history',{}); self.state.setdefault('tracks',{})
        self.book=None; self.tracks=[]; self.index=-1; self.sound=None; self.native=False; self.paused=False; self.pending=False; self.token=0; self.list_token=0; self.offset=0; self.mode='books'; self.volume=.8
        root=BoxLayout(orientation='vertical',padding=dp(8),spacing=dp(3))
        library=BoxLayout(orientation='vertical',spacing=dp(3))
        controls=BoxLayout(orientation='vertical',spacing=dp(3))
        root.add_widget(library);root.add_widget(controls)
        def fit_panels(*_):
            wide=platform=='android' and root.width>root.height
            root.orientation='horizontal' if wide else 'vertical'
            controls.size_hint_y=1 if wide else None
            if not wide:controls.height=controls.minimum_height
        root.bind(size=fit_panels)
        controls.bind(minimum_height=fit_panels)
        fit_panels()
        library.add_widget(Label(text='LIBRIVOX.NL | NL V5',font_size='20sp',size_hint_y=None,height=dp(34),color=(.35,.85,1,1)))
        self.query_value=''
        if platform!='android':library.add_widget(Label(text='www.librivox.nl',font_size='14sp',size_hint_y=None,height=dp(22)))
        search_row = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(4))
        library.add_widget(search_row)
        self.query = Button(text='Zoek een luisterboek', font_size='14sp',
                            size_hint_x=None, width=dp(154))
        self.query.bind(on_release=self.open_keyboard)
        search_row.add_widget(self.query)
        info = Button(text='Info', size_hint_x=None, width=dp(60))
        info.bind(on_release=self.show_info)
        search_row.add_widget(info)
        self.row(library,[('Zoeken',self.submit_search),('Vernieuw',lambda *_:self.search(False)),('Favorieten',lambda *_:self.saved('favorites')),('Historie',lambda *_:self.saved('history'))])
        self.status=Label(text='',font_size='13sp',halign='left',valign='middle',size_hint_y=None,height=dp(28)); self.status.bind(size=lambda w,s:setattr(w,'text_size',(max(1,s[0]-dp(12)),s[1]))); library.add_widget(self.status)
        scroll=ScrollView(size_hint_y=1,do_scroll_x=False,bar_width=dp(10),scroll_type=['bars','content']); self.results=GridLayout(cols=1,spacing=dp(3),size_hint_y=None); self.results.bind(minimum_height=self.results.setter('height')); scroll.add_widget(self.results); library.add_widget(scroll); self.result_scroll=scroll
        self.bookmark_playback=False
        self.offline_book=False
        self.cache_locks={}
        self.cache_guard=threading.Lock()
        self.transfer_progress={}
        self.prefetching=set()
        self.space_down=False
        self.audio_output=None
        self.disconnect_receiver=None
        if platform=='android':
            self.disconnect_receiver=android_audio.watch_disconnect(
                lambda:Clock.schedule_once(self.pause_on_disconnect))
        self.row(controls,[('Boeken',self.all_books),('Verder luisteren',self.resume_book),('Favoriet +',self.favorite),('Offline opslaan',self.download),('Beheer',self.manage)])
        self.now=Label(text='Geen hoofdstuk geselecteerd',size_hint_y=None,height=dp(30),font_size='13sp'); self.now.bind(size=lambda w,s:setattr(w,'text_size',s)); controls.add_widget(self.now)
        self.seek=Slider(min=0,max=1,value=0,size_hint_y=None,height=dp(28)); self.seek.bind(on_touch_up=self.seek_touch); controls.add_widget(self.seek)
        self.time=Button(text='00:00 / 00:00',size_hint_y=None,height=dp(24)); self.time.bind(on_release=self.jump_dialog); controls.add_widget(self.time)
        self.row(controls,[('Vorige',lambda *_:self.play(self.index-1)),('15 s terug',self.rewind),('Play / Pauze',self.toggle),('Stop',lambda *_:self.stop_playback()),('Volgende',lambda *_:self.play(self.index+1))])
        Window.bind(on_key_down=self.key_down,on_key_up=self.key_up)
        vol=Slider(min=0,max=1,value=.8,size_hint_y=None,height=dp(28)); vol.bind(value=self.set_volume); controls.add_widget(vol)
        Clock.schedule_interval(self.tick,.5)
        if self.recovery_needed:
            Clock.schedule_once(lambda dt:self.recovery_screen(),0)
        else:Clock.schedule_once(lambda dt:self.nl_page(NL_SITE),0)
        return root
    def show_info(self, *_):
        panel = BoxLayout(orientation='vertical', spacing=dp(8))
        panel.add_widget(Image(source=self.icon))
        panel.add_widget(Label(text='(c) Copyright Bij OuijaRecover.', size_hint_y=None, height=dp(32)))
        close = Button(text='Sluiten', size_hint_y=None, height=dp(40))
        panel.add_widget(close)
        popup = Popup(title='Info', content=panel, size_hint=(.9, .8))
        close.bind(on_release=popup.dismiss)
        popup.open()

    def open_keyboard(self,*_):
        field = TextInput(text=self.query_value, hint_text='Titel of auteur', multiline=False)
        def search():
            self.query_value = field.text.strip()
            self.search(True)
        confirm = self.dialog('Zoek een luisterboek', field, search, 'Zoeken')
        field.bind(on_text_validate=confirm)
        Clock.schedule_once(lambda dt: setattr(field, 'focus', True), .2)

    def submit_search(self, *_):
        if not self.query_value:
            self.open_keyboard()
            return
        self.search(True)
    def all_books(self,*_):
        self.query_value=''
        self.search(True)
    def row(self,parent,items):
        row=GridLayout(cols=len(items),size_hint_y=None,spacing=dp(3))
        def fit_row(*_):
            split=platform=='android' and len(items)>=5 and row.width<dp(450)
            row.cols=3 if split else len(items)
            row.height=dp(75 if split else 36)
        row.bind(width=fit_row)
        fit_row()
        for title,fn in items:
            b=Button(text=title,font_size='13sp',background_normal='',background_color=(.06,.23,.32,1)); b.bind(on_release=fn); row.add_widget(b)
            if fn==self.download:self.download_button=b
        parent.add_widget(row)
    def msg(self,text): self.status.text=str(text)
    def save(self):
        if self.recovery_needed:
            self.msg('Opslaan onderbroken. Kies Herstel bibliotheek onder Beheer.')
            return
        try:
            data=json.dumps(self.state).encode('ascii')
            try:_,previous=read_library(self.statefile)
            except FileNotFoundError:
                if self.backup.exists():raise ValueError('Bibliotheekbestand ontbreekt')
                previous=data
            if previous!=data or not self.backup.exists():atomic_write(self.backup,previous)
            if previous!=data or not self.statefile.exists():atomic_write(self.statefile,data)
        except ValueError as e:
            self.recovery_needed=True
            self.msg(f'{e}. Kies Herstel bibliotheek.')
        except OSError as e:self.msg(e)

    def recovery_screen(self):
        self.manage()
        self.msg('Bibliotheek onleesbaar of afwezig. Kies Herstel bibliotheek.')

    def restore_library(self,*_):
        try:state,data=read_library(self.backup)
        except (OSError,ValueError):
            self.msg('Geen leesbare reservekopie gevonden.')
            return
        def restore():
            try:atomic_write(self.statefile,data)
            except OSError as e:
                self.msg(e);return
            self.bookmark_playback=True
            self.stop_playback()
            self.book=None;self.tracks=[];self.index=-1
            self.now.text='Geen hoofdstuk geselecteerd'
            self.state=state
            for key in ('favorites','history','tracks'):self.state.setdefault(key,{})
            self.recovery_needed=False
            self.manage();self.msg('Bibliotheek hersteld')
        self.dialog('Herstel bibliotheek',Label(text='De opgeslagen reservekopie terugzetten?'),restore,'Herstellen')

    def work(self,fn,done,fail=None):
        def run():
            try:
                value=fn(); Clock.schedule_once(lambda dt:done(value),0)
            except Exception as e:
                message=str(e); Clock.schedule_once(lambda dt:(fail or self.msg)(message),0)
        threading.Thread(target=run,daemon=True).start()
    def entry(self,text,fn):
        b=Button(text=text,font_size='15sp',size_hint_y=None,height=dp(40),background_normal='',
                 background_color=(.12,.19,.24,1),halign='left',valign='middle',padding=(dp(8),dp(4)))
        b.bind(width=lambda w,width:setattr(w,'text_size',(width,None)))
        b.bind(texture_size=lambda w,size:setattr(w,'height',max(dp(40),size[1])))
        b.text_size=(b.width,None)
        b.bind(on_release=fn)
        self.results.add_widget(b)
    def search(self,reset):
        if reset and self.state.get('shelf'):
            self.list_token+=1
            self.show_shelf()
        else:self.nl_page(NL_SITE if reset else getattr(self,'nl_current',NL_SITE))

    def show_shelf(self):
        self.mode='nl'; self.nl_current=NL_SITE
        self.results.clear_widgets(); self.result_scroll.scroll_y=1
        query=self.query_value.strip().casefold()
        for url,label in self.state.get('shelf',[]):
            if query not in (label+' '+url).casefold():continue
            bid='nl-'+hashlib.sha256(url.encode()).hexdigest()
            tracks=self.state['tracks'].get(bid,[])
            count=sum(self.path(t).is_file() for t in tracks)
            if count:
                self.entry(f'{label} · Offline {count}/{len(tracks)}',
                           lambda _,u=url,ts=tracks,name=label:self.nl_tracks(u,ts,name,offline=True))
            else:self.entry(label,lambda _,u=url,name=label:self.nl_page(u,name))
        self.msg(f'{len(self.results.children)} resultaten op de boekenplank')
    def nl_page(self,url,title=None,shared=None):
        self.list_token+=1; token=self.list_token; self.mode='nl'; self.results.clear_widgets()
        self.result_scroll.scroll_y=1; self.msg('LibriVox.nl laden…'); self.nl_current=url
        def load():
            with request(url) as r:
                base=r.geturl(); raw=r.read(8*1024*1024); charset=r.headers.get_content_charset() or ('cp1252' if b'charset=windows-1252' in raw[:4096].lower() else 'utf-8')
            parser=SiteLinks(); parser.feed(raw.decode(charset,errors='replace'))
            links=[]; seen=set()
            candidates=parser.links
            if url==NL_SITE and parser.cover_titles:
                candidates=parser.cover_titles.items()
            elif parser.chapters:
                candidates=parser.chapters
            for href,label in candidates:
                full=urljoin(base,href); parts=urlsplit(full); host=(parts.hostname or '').lower(); path=parts.path.lower()
                if parts.scheme not in ('http','https') or full in seen or full==base:continue
                if not allowed(full):continue
                if path.endswith(('.jpg','.png','.gif','.css','.js','.pdf','.zip','.torrent')):continue
                seen.add(full); label=' '.join(label.split()) or unquote(parts.path.rsplit('/',1)[-1]) or host
                links.append((full,label))
            titles=[title for href,title in parser.cover_titles.items() if not allowed(urljoin(base,href))]
            return links,titles
        def done(result):
            if token!=self.list_token:return
            links,titles=result
            q=self.query_value.strip().casefold(); audio=[]; pages=[]
            for u,label in links:
                if urlsplit(u).path.lower().endswith(('.mp3','.ogg','.m4a','.m4b','.wav')):audio.append({'title':label,'url':u})
                else:pages.append((u,label))
            if url!=NL_SITE:self.entry('Terug naar LibriVox.nl',lambda *_:self.nl_page(NL_SITE))
            if url==NL_SITE and pages:
                shelf=[list(page) for page in pages]
                if self.state.get('shelf')!=shelf:
                    self.state['shelf']=shelf
                    self.save()
                self.show_shelf()
                return
            if audio:
                self.nl_tracks(url,audio,title)
                if shared:self.play_shared(*shared)
                return
            count=0
            for external_title in titles:
                if not q or q in external_title.casefold():
                    self.entry(external_title,lambda _,title=external_title:self.show_external_book(title))
                    count+=1
            for u,label in pages:
                if not q or q in (label+' '+u).casefold() or url!=NL_SITE:
                    self.entry(label,lambda _,u=u,label=label:self.nl_page(u,label))
                    count+=1
            self.msg(f'{count} resultaten | {len(audio)} audiobestanden' if count or audio else 'Geen resultaten op deze pagina.')
        def failed(e):
            if token!=self.list_token:return
            if url==NL_SITE and self.state.get('shelf'):
                self.show_shelf()
                self.msg('Offline · opgeslagen boekenplank')
                return
            self.msg('LibriVox.nl niet bereikbaar: '+e)
            self.entry('Opnieuw proberen',lambda *_:self.nl_page(url,title,shared))
        if url==NL_SITE and self.state.get('shelf'):self.show_shelf()
        self.work(load,done,failed)
    def show_external_book(self,title):
        panel=BoxLayout(orientation='vertical',padding=dp(12))
        panel.add_widget(Label(text='De boekpagina staat buiten www.librivox.nl.\nDit boek kan hier niet worden afgespeeld.',halign='center'))
        close=Button(text='Terug',size_hint_y=None,height=dp(44))
        panel.add_widget(close)
        popup=Popup(title=title,content=panel,size_hint=(.9,None),height=dp(220))
        close.bind(on_release=popup.dismiss)
        popup.open()
    def book_title(self,b):
        title=b.get('title','')
        if title and not allowed(title):return title
        url=b.get('url') or title
        return unquote(urlsplit(url).path.strip('/').split('/')[-1]).replace('-',' ').capitalize() or 'Luisterboek'
    def nl_tracks(self,url,tracks,title=None,offline=False):
        self.stop_playback(); self.list_token+=1; self.mode='tracks'; self.index=-1; self.results.clear_widgets()
        imported=url.startswith('own-book:')
        self.offline_book=offline or imported
        bid='nl-'+hashlib.sha256(url.encode()).hexdigest()
        previous=self.state['history'].get(bid,{'url':url})
        self.book={'id':bid,'title':title or self.book_title(previous),'url':url}; self.tracks=tracks
        if bid in self.state['favorites']:self.state['favorites'][bid]=self.book
        self.state['tracks'][bid]=tracks; self.state['history'][bid]=self.book; self.save()
        if imported:
            self.entry('Terug naar eigen boeken',self.own_library)
        elif offline:
            self.entry('Terug naar Mijn downloads',self.my_downloads)
            self.entry('Open officiële boekpagina',lambda *_:self.open_official_page(url))
            if any(not self.path(t).is_file() for t in tracks):
                missing=sum(not self.path(t).is_file() for t in tracks)
                noun='hoofdstuk' if missing==1 else 'hoofdstukken'
                self.entry(f'Nog {missing} {noun} downloaden',lambda *_:self.download(missing_only=True))
                self.entry('Alle hoofdstukken bekijken',lambda *_:self.nl_tracks(url,tracks,self.book_title(self.book)))
        else:self.entry('Terug naar de boekenplank',lambda *_:self.nl_page(NL_SITE))
        for i,t in enumerate(tracks):
            if not offline or self.path(t).is_file():
                label=f"{i+1}. {t['title']}" if offline else t['title']
                self.entry(label,lambda _,i=i:self.play(i,True))
        self.msg('Kies een gedownload hoofdstuk' if offline else f'{len(tracks)} audiobestanden beschikbaar')
    def open_official_page(self,url):
        import webbrowser
        if platform=='android' and allowed(url):
            try:android_audio.open_url(url)
            except Exception as e:self.msg(e)
            return
        if allowed(url) and webbrowser.open(url):return
        self.msg('De boekpagina kon niet worden geopend.')
    def saved(self,key):
        self.list_token+=1; self.mode='saved'; self.results.clear_widgets()
        for b in reversed(list(self.state[key].values())): self.entry(self.book_title(b),lambda _,b=b:self.open_book(b))
        name='Favorieten' if key=='favorites' else 'Historie'
        self.msg(f'{name} ({len(self.state[key])})' if self.state[key] else f'{name} is leeg')
    def open_book(self,b):
        url=b.get('url') or b.get('title','')
        tracks=[t for t in self.state['tracks'].get(str(b['id']),[]) if allowed(t.get('url','')) or local_track(t.get('url',''))]
        if not allowed(url) and not url.startswith('own-book:'):self.msg('Externe bron niet toegestaan');return
        if tracks:self.nl_tracks(url,tracks,self.book_title(b))
        else:self.nl_page(url,self.book_title(b))
    def resume_book(self,*_):
        last=self.state.get('last_played',{})
        book=self.state['history'].get(last.get('book'))
        if book:
            tracks=[t for t in self.state['tracks'].get(book['id'],[]) if allowed(t['url']) or local_track(t['url'])]
            for index,track in enumerate(tracks):
                if track['url']==last.get('track'):
                    self.open_book(book)
                    self.play(index,True,rewind_seconds=5)
                    return
        self.msg('Er is nog geen boek om te hervatten.')
    def favorite(self,*_):
        if not self.book:self.msg('Open eerst een boek met audio');return
        if self.book:self.state['favorites'][str(self.book['id'])]=self.book; self.save(); self.msg('Favoriet opgeslagen')
    def manage(self,*_):
        self.list_token+=1
        self.results.clear_widgets()
        self.result_scroll.scroll_y=1
        self.entry('Mijn downloads',self.my_downloads)
        self.entry('Eigen boeken importeren en openen',self.own_library)
        self.entry('Luisterplek delen',self.share_position)
        self.entry('Gedeelde luisterplek openen',self.receive_position)
        self.entry('Herstel bibliotheek',self.restore_library)
        if os.name=='nt' or platform=='android':self.entry('Geluidsuitvoer kiezen',self.output_settings)
        self.entry('Bladwijzer maken bij huidige passage',self.name_bookmark)
        self.entry('Opgeslagen bladwijzers',self.list_bookmarks)
        self.entry('Favorieten opruimen',lambda *_:self.cleanup_list('favorites'))
        self.entry('Downloads opruimen',lambda *_:self.cleanup_list('downloads'))
        self.msg('Beheer')

    def own_library(self,*_):
        self.list_token+=1;self.results.clear_widgets()
        self.entry('Terug naar beheer',self.manage)
        self.entry('MP3-map importeren',lambda *_:self.import_book(True))
        self.entry('M4B-bestand importeren',lambda *_:self.import_book(False))
        for book in self.state['history'].values():
            if book.get('url','').startswith('own-book:'):
                self.entry(self.book_title(book),lambda _,b=book:self.open_book(b))
        self.msg('Eigen luisterboeken')

    def import_book(self,tree):
        def finish(result):
            self.nl_tracks(*result)
            self.msg(f'{len(self.tracks)} audiobestand(en) geïmporteerd')
        def selected(source):
            def load():
                if platform=='android':
                    title,files=android_audio.documents(source,tree)
                    opener=android_audio.open_document
                else:
                    path=Path(source)
                    title=path.name if tree else path.stem
                    files=([(str(p.relative_to(path)),p) for p in path.rglob('*') if p.is_file() and p.suffix.lower()=='.mp3']
                           if tree else [(path.name,path)])
                    opener=lambda p:p.open('rb')
                if not tree and (not files or not files[0][0].lower().endswith('.m4b')):
                    raise ValueError('Kies een M4B-bestand.')
                return copy_book(title,files,self.folder,self.path,opener)
            self.msg('Eigen luisterboek kopiëren…')
            self.work(load,finish)
        try:
            if platform=='android':
                android_audio.pick_book(tree,selected)
            else:
                from tkinter import Tk,filedialog
                window=Tk();window.withdraw()
                try:
                    source=(filedialog.askdirectory(parent=window) if tree else
                            filedialog.askopenfilename(parent=window,filetypes=[('Luisterboek','*.m4b')]))
                finally:window.destroy()
                if source:selected(source)
        except Exception as e:self.msg(e)

    def share_position(self,*_):
        if self.sound:
            book=self.book;track=self.tracks[self.index]['url'];seconds=self.position()[0]
        else:
            last=self.state.get('last_played',{})
            book=self.state['history'].get(last.get('book'))
            if not book:self.msg('Speel eerst een hoofdstuk.');return
            track=last['track'];seconds=self.state.get('position',{}).get(track,0)
        code=share_code(book.get('url') or book['title'],track,seconds)
        Clipboard.copy(code)
        self.msg('Luisterplekcode gekopieerd · plak deze op je andere apparaat')
        if platform=='android':
            try:android_audio.share_text(code)
            except Exception:self.msg('Gebruik de gekopieerde luisterplekcode.')

    def receive_position(self,*_):
        copied=Clipboard.paste() or ''
        field=TextInput(hint_text='Plak de luisterplekcode',text=copied if copied.startswith('LV1.') else '',multiline=False)
        def accept():
            try:book,track,seconds=read_code(field.text)
            except ValueError as e:self.msg(e);return False
            for b in self.state['history'].values():
                if b.get('url',b['title'])==book or local_track(track):
                    if any(t['url']==track for t in self.state['tracks'].get(b['id'],[])):
                        self.open_book(b);self.play_shared(track,seconds);return
            if local_track(track):
                self.msg('Importeer dit audiobestand eerst op dit apparaat en open de code opnieuw.')
            elif allowed(book) and allowed(track):
                self.nl_page(book,shared=(track,seconds))
            else:self.msg('Onbekende boekbron.')
        self.dialog('Gedeelde luisterplek openen',field,accept,'Luisteren')

    def play_shared(self,track,seconds):
        for i,t in enumerate(self.tracks):
            if t['url']==track:
                self.play(i,start_position=seconds);return
        self.msg('Het gedeelde hoofdstuk is niet gevonden.')

    def output_settings(self,*_):
        if platform=='android':
            self.list_token+=1;self.results.clear_widgets()
            self.entry('Terug naar beheer',self.manage)
            self.entry('Android-standaard',lambda *_:self.select_android_output(None))
            for device in android_audio.output_devices():
                self.entry(android_audio.device_name(device),
                           lambda _,d=device:self.select_android_output(d))
            active=self.sound.getRoutedDevice() if self.sound and self.native else None
            self.msg('Actief: '+android_audio.device_name(active) if active else 'Kies de geluidsuitvoer')
            return
        name=default_output_name()
        info=Label(text=f'Windows-standaard: {name}\nKies de uitvoer voor deze speler in de volumemixer.',halign='center')
        info.bind(size=lambda w,s:setattr(w,'text_size',(s[0],None)))
        def open_mixer():
            try:os.startfile('ms-settings:apps-volume')
            except OSError as e:self.msg(e)
        self.dialog('Geluidsuitvoer',info,open_mixer,'Open volumemixer')

    def select_android_output(self,device):
        if self.native and self.sound and not self.sound.setPreferredDevice(device):
            self.msg('Deze uitgang is niet beschikbaar.')
            return
        self.state['android_output']=android_audio.device_key(device) if device else None
        self.save()
        self.msg('Uitvoervoorkeur opgeslagen')

    def pause_on_disconnect(self,*_):
        if self.sound and not self.paused and not self.pending:
            self.toggle()
            self.remember()
            self.msg('Koptelefoon losgekoppeld · gepauzeerd')

    def my_downloads(self,*_):
        self.list_token+=1
        self.results.clear_widgets()
        self.result_scroll.scroll_y=1
        self.entry('Terug naar beheer',self.manage)
        books=0
        for bid,book in reversed(list(self.state['history'].items())):
            tracks=[t for t in self.state['tracks'].get(bid,[]) if allowed(t.get('url',''))]
            count=sum(self.path(t).is_file() for t in tracks)
            if not count:continue
            books+=1
            status='Volledig' if count==len(tracks) else 'Gedeeltelijk'
            title=self.book_title(book)
            url=book.get('url') or book['title']
            label=f'{title} · {status} ({count}/{len(tracks)})'
            self.entry(label,lambda _,u=url,ts=tracks,name=title:self.nl_tracks(u,ts,name,offline=True))
        self.msg('Mijn downloads · Kies een boek' if books else 'Er staan nog geen audioboeken op deze pc.')

    def dialog(self,title,widget,action,accept):
        panel=BoxLayout(orientation='vertical',padding=dp(8),spacing=dp(5))
        panel.add_widget(widget)
        popup=Popup(title=title,content=panel,size_hint=(.9,None),height=dp(190))
        def confirm(*_):
            if action() is not False:popup.dismiss()
        self.row(panel,[('Annuleren',popup.dismiss),(accept,confirm)])
        popup.open()
        return confirm

    def name_bookmark(self,*_):
        if not self.sound or self.pending:
            self.msg('Speel of pauzeer eerst een hoofdstuk.')
            return
        book_id=self.book['id']
        track=self.tracks[self.index]
        seconds=self.position()[0]
        field=TextInput(hint_text='Naam van de passage',multiline=False)
        def store():
            name=field.text.strip()
            if not name:
                field.hint_text='Vul eerst een naam in'
                field.focus=True
                return False
            self.state.setdefault('bookmarks',[]).append(dict(
                name=name,book=book_id,track=track['url'],seconds=seconds))
            self.save()
            self.list_bookmarks()
        confirm=self.dialog('Bladwijzer maken',field,store,'Opslaan')
        field.bind(on_text_validate=confirm)
        field.focus=True

    def list_bookmarks(self,*_):
        self.results.clear_widgets()
        self.entry('Terug naar beheer',self.manage)
        marks=self.state.get('bookmarks',[])
        for mark in reversed(marks):
            book=self.state['history'].get(mark['book'])
            if book:
                minutes,seconds=divmod(int(mark['seconds']),60)
                label=f"{mark['name']} · {self.book_title(book)} · {minutes}:{seconds:02d}"
                self.entry(label,lambda _,m=mark,b=book:self.open_bookmark(b,m))
        self.msg('Kies een passage' if marks else 'Nog geen bladwijzers')

    def open_bookmark(self,book,mark):
        self.open_book(book)
        if self.book and self.book['id']==book['id']:
            for i,track in enumerate(self.tracks):
                if track['url']==mark['track']:
                    self.play(i,bookmark_position=mark['seconds'])
                    return
        self.msg('Dit hoofdstuk is niet beschikbaar.')

    def cleanup_list(self,kind):
        self.results.clear_widgets()
        self.entry('Terug naar beheer',self.manage)
        books=self.state['favorites' if kind=='favorites' else 'history']
        count=0
        for bid,book in books.items():
            if kind=='downloads' and not any(p.is_file() for p in self.book_paths(bid)):
                continue
            self.entry(self.book_title(book),lambda _,b=book:self.confirm_cleanup(kind,b))
            count+=1
        name='favorieten' if kind=='favorites' else 'boeken met gedownloade audio'
        self.msg(f'{count} {name} · Kies een boek om op te ruimen')

    def book_paths(self,bid):
        return {self.path(t) for t in self.state['tracks'].get(bid,[]) if t.get('url')}

    def confirm_cleanup(self,kind,book):
        question=('Dit boek uit je favorieten verwijderen?' if kind=='favorites'
                  else 'De gedownloade audio van dit boek wissen?')
        self.dialog(self.book_title(book),Label(text=question),
                    lambda:self.cleanup(kind,book),'Verwijderen')

    def cleanup(self,kind,book):
        bid=book['id']
        if kind=='favorites':
            self.state['favorites'].pop(bid,None)
            self.save()
            message='Favoriet verwijderd'
        else:
            if self.pending or self.download_button.disabled:
                self.msg('Wacht tot de audio is geladen en probeer het opnieuw.')
                return
            paths=self.book_paths(bid)
            if paths & self.prefetching:
                self.msg('Het volgende hoofdstuk wordt geladen. Probeer het wissen daarna opnieuw.')
                return
            if self.sound and self.path(self.tracks[self.index]) in paths:
                self.stop_playback()
            try:
                for path in paths:path.unlink(missing_ok=True)
            except OSError as error:
                self.msg(f'Wissen niet voltooid: {error}')
                return
            message='Gedownloade audio gewist'
        self.cleanup_list(kind)
        self.msg(message)
    def path(self,t):
        ext=Path(urlsplit(t['url']).path).suffix.lower()
        if ext not in ('.mp3','.ogg','.m4a','.m4b','.wav'):ext='.mp3'
        return self.folder/(hashlib.sha256(t['url'].encode()).hexdigest()+ext)
    def cache(self,t):
        p=self.path(t)
        if local_track(t['url']):
            if not p.is_file():raise FileNotFoundError('Importeer dit boek opnieuw.')
            return str(p)
        with self.cache_guard:
            lock=self.cache_locks.setdefault(p,threading.Lock())
        with lock:
            return self.cache_file(t,p)

    def cache_file(self,t,p):
        if p.exists():return str(p)
        tmp=p.with_name(p.name+'.'+str(threading.get_ident())+'.part')
        try:
            with request(t['url']) as r, tmp.open('wb') as f:
                total=r.headers.get('Content-Length','')
                total=int(total) if total.isdecimal() else 0
                received=0
                while True:
                    chunk=r.read(65536)
                    if not chunk:break
                    f.write(chunk)
                    received+=len(chunk)
                    with self.cache_guard:self.transfer_progress[p]=(received,total)
            if tmp.stat().st_size==0:raise ValueError('Leeg audiobestand')
            os.replace(tmp,p); return str(p)
        finally:
            with self.cache_guard:self.transfer_progress.pop(p,None)
            tmp.unlink(missing_ok=True)

    def preload_next(self):
        i=self.index+1
        if self.offline_book or self.bookmark_playback or i>=len(self.tracks):return
        track=self.tracks[i]
        path=self.path(track)
        if not allowed(track['url']) or path.is_file() or path in self.prefetching:return
        self.prefetching.add(path)
        def finished(_):
            self.prefetching.discard(path)
        self.work(lambda:self.cache(track),finished,finished)
    def download(self,*_,missing_only=False):
        if not self.tracks:self.msg('Open eerst een boek');return
        if self.download_button.disabled:return
        tracks=[t for t in self.tracks if not missing_only or not self.path(t).is_file()]
        if not tracks:self.msg('Alle hoofdstukken staan op deze pc.');return
        view_token=self.list_token
        self.download_button.disabled=True
        def progress(n):
            self.download_button.text=f'Download {n}/{len(tracks)}'
        def finish(message):
            self.download_button.text='Offline opslaan'
            self.download_button.disabled=False
            if missing_only and view_token==self.list_token:self.my_downloads()
            self.msg(message)
        progress(0)
        def load():
            for n,t in enumerate(tracks,1):
                self.cache(t)
                Clock.schedule_once(lambda dt,n=n:progress(n))
            return len(tracks)
        self.work(load,lambda n:finish(f'{n} hoofdstukken offline opgeslagen'),finish)
    def stop_playback(self):
        self.remember(); self.token+=1; self.pending=False
        if self.sound:
            try:
                if self.native:
                    android_audio.controls.detach(android_audio.activity())
                    self.sound.release()
                else:self.sound.stop(); self.sound.unload()
            except Exception:pass
        self.sound=None; self.paused=False; self.seek.value=0
    def play(self,i,resume=False,bookmark_position=None,rewind_seconds=0,start_position=None):
        if not self.tracks:self.msg('Open eerst een boek met audio');return
        if not 0<=i<len(self.tracks):self.msg('Geen hoofdstuk in deze richting');return
        if self.offline_book and not self.path(self.tracks[i]).is_file():
            self.msg(f'Hoofdstuk {i+1} is niet gedownload.')
            return
        if not (allowed(self.tracks[i]['url']) or local_track(self.tracks[i]['url'])):self.msg('Externe audio niet toegestaan');return
        self.stop_playback(); self.index=i; t=self.tracks[i]; token=self.token; self.pending=True
        self.bookmark_playback=bookmark_position is not None
        self.now.text=f"Hoofdstuk {i+1} van {len(self.tracks)} · {t['title']}"
        position=self.state.get('position',{}).get(t['url'],0) if resume else 0
        position=max(0,position-rewind_seconds)
        if self.bookmark_playback:position=bookmark_position
        if start_position is not None:position=start_position
        def error(e):
            if token==self.token:self.pending=False; self.msg(e)
        def native_ready(m):
            if token!=self.token:m.release();return
            self.sound=m; self.native=True; self.pending=False
            try:
                preferred=self.state.get('android_output')
                if preferred:
                    device=next((d for d in android_audio.output_devices() if android_audio.device_key(d)==preferred),None)
                    if device:m.setPreferredDevice(device)
                m.setVolume(self.volume,self.volume)
                m.seekTo(int(position*1000));m.start();self.msg('Afspelen')
                android_audio.controls.attach(android_audio.activity(),m,self.book_title(self.book),t['title'])
                self.remember()
                self.preload_next()
            except Exception as e:error(str(e))
        def local_ready(source):
            if token!=self.token:return
            try:
                self.native=False
                self.sound=WindowsMP3(source) if os.name=='nt' and source.lower().endswith(('.mp3','.m4b')) else SoundLoader.load(source)
                if not self.sound:raise RuntimeError('Geen MP3-audioprovider beschikbaar')
                self.sound.volume=self.volume; self.sound.play(); self.sound.seek(position); self.pending=False; self.msg('Afspelen')
                self.audio_output=default_audio_output()
                self.remember()
                self.preload_next()
            except Exception as e:error(str(e))
        self.msg('Audio laden…')
        if platform=='android':
            offline=self.offline_book
            self.work(lambda:android_audio.prepare(str(self.path(t)) if offline else self.cache(t)),native_ready,error)
        elif self.offline_book:local_ready(str(self.path(t)))
        else:self.work(lambda:self.cache(t),local_ready,error)
    def position(self):
        if not self.sound:return 0,0
        if self.native:return self.sound.getCurrentPosition()/1000,self.sound.getDuration()/1000
        return (self.pausepos if self.paused else max(0,self.sound.get_pos())),self.sound.length or 0
    def remember(self):
        if self.bookmark_playback:return
        if self.sound and 0<=self.index<len(self.tracks):
            try:
                track=self.tracks[self.index]['url']
                self.state.setdefault('position',{})[track]=self.position()[0]
                self.state['last_played']={'book':self.book['id'],'track':track}
                self.save()
            except Exception:pass
    def key_down(self,window,key,scancode,text,modifiers):
        if getattr(self.query,'focus',False) or any(isinstance(w,Popup) for w in window.children):
            return
        if key==32 and not modifiers and self.tracks:
            if not self.space_down:
                self.space_down=True
                self.toggle()
            return True
        if key==276 and self.sound:
            self.rewind()
            return True
    def key_up(self,window,key,*_):
        if key==32:self.space_down=False
    def rewind(self,*_):
        if not self.sound:
            self.msg('Open eerst een hoofdstuk')
            return
        target=max(0,self.position()[0]-15)
        if self.native:self.sound.seekTo(int(target*1000))
        elif self.paused:self.pausepos=target
        else:self.sound.seek(target)
        self.seek.value=target
        self.remember()
    def toggle(self,*_):
        if self.pending:return
        if not self.sound:self.play(max(0,self.index),True);return
        try:
            if self.native:
                android_audio.controls.command('toggle')
                self.paused=android_audio.controls.isPaused()
                return
            else:
                if self.paused:self.sound.play(); self.sound.seek(self.pausepos)
                else:self.pausepos=self.position()[0]; self.sound.stop()
            self.paused=not self.paused
        except Exception as e:self.msg(e)
    def set_volume(self,_,v):
        self.volume=v
        if self.sound:
            try:
                if self.native:self.sound.setVolume(v,v)
                else:self.sound.volume=v
            except Exception:pass
    def seek_touch(self,w,touch):
        if self.sound and w.collide_point(*touch.pos):
            try:
                if self.native:self.sound.seekTo(int(w.value*1000))
                else:
                    if self.paused:self.pausepos=w.value
                    else:self.sound.seek(w.value)
            except Exception as e:self.msg(e)
    def jump_dialog(self,*_):
        if not self.sound:
            self.msg('Open eerst een hoofdstuk.')
            return
        field=TextInput(hint_text='mm:ss of uu:mm:ss',multiline=False)
        token=self.token
        def jump():
            if token!=self.token or not self.sound:return
            parts=field.text.strip().split(':')
            try:
                if len(parts) not in (2,3) or not all(p.isascii() and p.isdigit() for p in parts):raise ValueError
                values=list(map(int,parts))
                if any(v>=60 for v in values[1:]):raise ValueError
                seconds=0
                for v in values:seconds=seconds*60+v
                if seconds>self.position()[1]:raise ValueError
            except ValueError:
                field.text='';field.hint_text='Kies een geldig tijdstip binnen dit hoofdstuk'
                return False
            if self.native:self.sound.seekTo(seconds*1000)
            elif self.paused:self.pausepos=seconds
            else:self.sound.seek(seconds)
            self.seek.value=seconds
            self.remember()
        confirm=self.dialog('Spring naar tijdstip',field,jump,'Spring')
        field.bind(on_text_validate=confirm);field.focus=True
    def tick(self,dt):
        if self.pending:
            with self.cache_guard:progress=self.transfer_progress.get(self.path(self.tracks[self.index]))
            if progress:
                received,total=progress
                amount=f'{received/1e6:.1f}'.replace('.',',')
                maximum=f'{total/1e6:.1f}'.replace('.',',')
                self.msg(f'Audio laden · {amount} van {maximum} MB' if total else f'Audio laden · {amount} MB')
            return
        if not self.sound:return
        try:
            if self.native:self.paused=android_audio.controls.isPaused()
            output=default_audio_output()
            changed=self.audio_output is not None and self.audio_output!=output
            self.audio_output=output
            if changed and not self.paused:
                self.toggle()
                self.msg('Geluidsuitvoer gewijzigd · gepauzeerd')
                return
            if not self.paused and (not self.sound.isPlaying() if self.native else self.sound.state=='stop'):
                next_index = self.index + 1
                self.stop_playback()
                if self.bookmark_playback:
                    self.msg('Einde van de passage. Kies Verder luisteren voor je gewone luisterpositie.')
                    return
                self.state.get('position',{}).pop(self.tracks[self.index]['url'],None)
                if next_index < len(self.tracks):
                    self.play(next_index)
                else:
                    self.index = -1
                    self.state.pop('last_played',None)
                    self.save()
                    self.msg('Boek afgelopen')
                return
            pos,total=self.position()
            if self.paused and not self.native:pos=self.pausepos
            self.seek.max=max(1,total)
            if not getattr(self.seek,'_touch',None):self.seek.value=pos
            fmt=lambda v:f'{int(v)//60:02d}:{int(v)%60:02d}'
            self.time.text=fmt(pos)+' / '+fmt(total)
            if int(pos)%10==0:self.remember()
        except Exception:pass
    def on_pause(self):self.remember();return True
    def on_stop(self):
        if self.disconnect_receiver:self.disconnect_receiver.stop()
        Window.unbind(on_key_down=self.key_down,on_key_up=self.key_up)
        self.stop_playback()

if __name__=='__main__':Player().run()
