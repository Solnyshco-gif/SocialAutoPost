#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Локальная проверка и ручная публикация оформления V13.
В рабочем боте используется тот же модуль vk_story_mobile_style.py.
"""
import argparse
from pathlib import Path
from vk_story_mobile_style import load_vk, get_post, photo_urls, fetch_photo, headline, make_story, get_upload_url, publish


def main():
    p=argparse.ArgumentParser()
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument('--preview', action='store_true')
    g.add_argument('--publish', action='store_true')
    p.add_argument('--post-id', type=int, required=True)
    p.add_argument('--group-id', type=int, default=242330237)
    args=p.parse_args()
    if args.post_id <= 0 or args.group_id == 0:
        p.error('Нужны корректные ID')
    vk=load_vk()
    post=get_post(vk, args.group_id, args.post_id)
    urls=photo_urls(post)
    if not urls:
        raise RuntimeError('В записи нет фотографий')
    photos=[fetch_photo(vk,u) for u in urls]
    path=Path(__file__).resolve().parent/'vk_story_preview.jpg'
    bbox=make_story(photos,headline(post),path,layout_key=args.post_id)
    print('Предпросмотр:',path)
    if args.preview:
        print('Публикации не было')
        return
    approval=input('Опубликовать историю? Введи ДА: ').strip()
    if approval != 'ДА':
        print('Отменено')
        return
    url=get_upload_url(vk,args.group_id,args.post_id,bbox)
    result=publish(vk,url,path)
    print('VK ответил на stories.save:', type(result).__name__)
    print('Проверь историю в группе ВК')

if __name__ == '__main__':
    main()
