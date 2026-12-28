# Privacy Policy / Политика конфиденциальности — EMS Reporter

**Last updated / Дата обновления:** 2026-12-28

## English

**EMS Reporter** is an open-source desktop application designed to help players automate report preparation and optionally upload screenshots to their own Google Drive or Yandex Disk. Using cloud upload is optional; the application works fully offline otherwise.

### 1. Data We Access
When you choose to sign in with **Google**, EMS Reporter requests only the minimal Google Drive permission:
- `https://www.googleapis.com/auth/drive.file` — access **only** to folders and files created by EMS Reporter itself. The application cannot view, modify, or delete any other files on your Google Drive.
- Basic profile email (`userinfo.email`) — used solely to display which Google account is currently signed in inside the application window.

When you choose to sign in with **Yandex Disk**, EMS Reporter requests only:
- `cloud_api:disk.app_folder` — access **only** to the application folder (`Приложения` / `Apps` on Yandex Disk) created for EMS Reporter. The application cannot view, modify, or delete any other files on your Yandex Disk.
- `cloud_api:disk.info` — disk quota/usage information, used solely to warn you about insufficient free space before uploading.
- Your Yandex login/display name — used solely to display which Yandex account is currently signed in inside the application window.

### 2. How Data Is Stored and Used
- **Local storage only:** Your OAuth access/refresh token is stored exclusively on your local computer, encrypted via Windows DPAPI (`%LOCALAPPDATA%\EMS_Reporter\gdrive_token.dat` for Google and `%LOCALAPPDATA%\EMS_Reporter\yadisk_token.dat` for Yandex). Tokens are never transmitted to the developer or any third-party servers.
- **No analytics or tracking:** EMS Reporter does not collect telemetry, analytics, or personal data.
- **Direct communication:** All cloud API requests go directly from your computer to Google or Yandex servers over HTTPS.
- **Report settings** (`%LOCALAPPDATA%\EMS_Reporter\ems_config.json`) and screenshots are stored locally on your computer. Uploaded folders are published by link ("anyone with the link can view") so they can be attached to reports; you can revoke access or delete the folder in your cloud account at any time.

### 3. Revoking Access
You can sign out inside the application at any time (this deletes the locally stored token), or revoke access in your account settings:
- Google: [Google Account Permissions](https://myaccount.google.com/permissions)
- Yandex: [Yandex ID — Applications with access](https://id.yandex.ru/security/apps)

### 4. Contact
Repository: https://github.com/Zefous/EMS-Reporter

---

## Русский

**EMS Reporter** — десктопное приложение с открытым исходным кодом для автоматизации отчётов и (по желанию пользователя) выгрузки скриншотов на собственный Google Диск или Яндекс Диск. Выгрузка в облако необязательна — без неё программа полностью работает локально.

### 1. Какие данные запрашиваются
При входе через **Google** программа запрашивает только минимально необходимые права:
- `https://www.googleapis.com/auth/drive.file` — доступ **только** к тем папкам и файлам, которые создала сама программа EMS Reporter. Приложение не имеет доступа к остальным файлам на вашем Google Диске.
- Email профиля (`userinfo.email`) — используется исключительно для отображения текущего аккаунта в окне программы.

При входе через **Яндекс Диск** программа запрашивает только:
- `cloud_api:disk.app_folder` — доступ **только** к папке приложения EMS Reporter (раздел `Приложения` на Яндекс Диске). Приложение не имеет доступа к остальным файлам на вашем Яндекс Диске.
- `cloud_api:disk.info` — сведения о квоте/занятом месте на Диске, используются исключительно для предупреждения о нехватке места перед загрузкой.
- Логин/имя вашего Яндекс-аккаунта — используется исключительно для отображения текущего аккаунта в окне программы.

### 2. Хранение и передача данных
- **Только локальное хранение:** токен авторизации сохраняется исключительно на вашем компьютере в зашифрованном виде через Windows DPAPI (`%LOCALAPPDATA%\EMS_Reporter\gdrive_token.dat` для Google и `%LOCALAPPDATA%\EMS_Reporter\yadisk_token.dat` для Яндекса) и никогда не отправляется разработчику или третьим лицам.
- **Без телеметрии:** программа не собирает статистику, аналитику или персональные данные.
- **Прямое соединение:** все запросы к API Google Диска и Яндекс Диска идут напрямую с вашего компьютера на серверы Google или Яндекса по HTTPS.
- **Настройки отчётов** (`%LOCALAPPDATA%\EMS_Reporter\ems_config.json`) и скриншоты хранятся локально на вашем компьютере. Загруженные папки публикуются по ссылке («у кого есть ссылка — может просматривать»), чтобы их можно было прикрепить к отчёту; доступ можно в любой момент отозвать или удалить папку в облачном аккаунте.

### 3. Отзыв доступа
Вы можете выйти из аккаунта в окне программы в любой момент (это удаляет локально сохранённый токен) или отозвать доступ в настройках аккаунта:
- Google: [Разрешения аккаунта Google](https://myaccount.google.com/permissions)
- Яндекс: [Яндекс ID — приложения с доступом](https://id.yandex.ru/security/apps)

### 4. Контакты
Репозиторий проекта: https://github.com/Zefous/EMS-Reporter
