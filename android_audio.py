from android.broadcast import BroadcastReceiver
from jnius import autoclass, cast
controls = autoclass('nl.luisterboeken.librivoxplayer.ListenService')


def activity():
    return autoclass('org.kivy.android.PythonActivity').mActivity


def output_devices():
    manager = cast('android.media.AudioManager', activity().getSystemService('audio'))
    return list(manager.getDevices(2))  # GET_DEVICES_OUTPUTS


def device_key(device):
    return [device.getType(), str(device.getProductName().toString())]


def device_name(device):
    kinds = {1: 'Oortelefoon', 2: 'Luidspreker', 3: 'Headset', 4: 'Koptelefoon',
             7: 'Bluetooth', 8: 'Bluetooth', 22: 'USB-headset', 26: 'Bluetooth LE'}
    kind, name = device_key(device)
    return f'{kinds.get(kind, "Audio")} · {name}'


def prepare(path):
    player = autoclass('android.media.MediaPlayer')()
    try:
        player.setDataSource(path)
        player.prepare()
        return player
    except Exception:
        player.release()
        raise


def watch_disconnect(callback):
    receiver = BroadcastReceiver(lambda *_: callback(),
                                 actions=['android.media.AUDIO_BECOMING_NOISY'])
    receiver.start()
    return receiver


def open_url(url):
    intent = autoclass('android.content.Intent')
    uri = autoclass('android.net.Uri').parse(url)
    activity().startActivity(intent(intent.ACTION_VIEW, uri))


def pick_book(tree, selected):
    from android import activity as events
    from kivy.clock import Clock
    Intent = autoclass('android.content.Intent')
    intent = Intent(Intent.ACTION_OPEN_DOCUMENT_TREE if tree else Intent.ACTION_OPEN_DOCUMENT)
    if not tree:
        intent.setType('*/*')
        intent.addCategory(Intent.CATEGORY_OPENABLE)
    def result(request, status, data):
        if request != 6812:return
        events.unbind(on_activity_result=result)
        if status == -1 and data:
            uri=data.getData()
            Clock.schedule_once(lambda dt:selected(uri))
    events.bind(on_activity_result=result)
    try:activity().startActivityForResult(intent,6812)
    except Exception:
        events.unbind(on_activity_result=result)
        raise


def documents(uri, tree):
    docs=autoclass('android.provider.DocumentsContract')
    resolver=activity().getContentResolver()
    def rows(target, columns):
        cursor=resolver.query(target,columns,None,None,None)
        if not cursor:raise IOError('Kan de gekozen bestanden niet lezen.')
        try:
            while cursor.moveToNext():
                yield [str(cursor.getString(i)) for i in range(len(columns))]
        finally:cursor.close()
    if not tree:
        name,=next(iter(rows(uri,['_display_name'])))
        return name.rsplit('.',1)[0],[(name,uri)]
    root=docs.getTreeDocumentId(uri)
    doc=docs.buildDocumentUriUsingTree(uri,root)
    title,=next(iter(rows(doc,['_display_name'])))
    files=[]
    todo=[('',root)]
    while todo:
        prefix,parent=todo.pop()
        children=docs.buildChildDocumentsUriUsingTree(uri,parent)
        for key,name,kind in rows(children,['document_id','_display_name','mime_type']):
            if kind=='vnd.android.document/directory':todo.append((prefix+name+'/',key))
            elif name.lower().endswith('.mp3'):
                files.append((prefix+name,docs.buildDocumentUriUsingTree(uri,key)))
    return title,files


def open_document(uri):
    import os
    desc=activity().getContentResolver().openFileDescriptor(uri,'r')
    return os.fdopen(desc.detachFd(),'rb')


def share_text(text):
    Intent=autoclass('android.content.Intent')
    intent=Intent(Intent.ACTION_SEND)
    intent.setType('text/plain')
    intent.putExtra(Intent.EXTRA_TEXT,text)
    activity().startActivity(Intent.createChooser(intent,'Luisterplek delen'))
