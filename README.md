# ИП Дмитрий Шевченко

Система планирования замены оборудования. Один контейнер, база внутри него. Как читать экраны — в `docs/rukovodstvo.md`.

Вход: `admin` / `admin`, `director` / `director`, `engineer` / `engineer`, `economist` / `economist`.

## Развёртывание на другом компьютере

Нужен Docker Desktop и файл `pzuvo.tar` из этой папки.

1. Установите Docker Desktop для Windows, если его ещё нет: https://docs.docker.com/desktop/setup/install/windows-install/
2. Запустите Docker Desktop из меню Пуск. Дождитесь, пока в трее у кита не появится состояние Running. Пока Docker не запущен, команды ниже отвечают, что не могут подключиться к серверу.
3. Скопируйте `pzuvo.tar` на этот компьютер.
4. В PowerShell в папке с файлом:

```
docker load -i pzuvo.tar
docker run -d --name pzuvo -p 8000:8000 pzuvo
```

5. Откройте http://localhost:8000

Остановка и следующий запуск того же контейнера сохраняют введённое оборудование:

```
docker stop pzuvo
docker start pzuvo
```

`docker rm` и новый `docker run` создают пустую базу: каталог и учётные записи есть, карточки техники нет. Так же ведёт себя `docker compose up --build`.

Если порт 8000 занят, в команде запуска укажите другой левый порт, например `-p 8001:8000`, и откройте http://localhost:8001

## Сборка tar на машине с исходниками

Docker Desktop должен быть запущен.

```
docker build -t pzuvo .
docker save -o pzuvo.tar pzuvo
```

В образ попадает программа, а не записи из уже работающего контейнера.

## Проверки

```
.venv\Scripts\python -m pytest tests -q
```
