# Contents

* [Minimum server requirements](#minimum)
* [Choose your path - easy way or hard way](#choose-path)
* [Setup Database](#setup-database)
* [Install Python Libraries](#install-python-libraries)
* [Install additional requirements](#install-additional-requirements)      
* [Setup pyfedi](#setup-pyfedi)
* [Setup .env file](#setup-env-file)
* [Initialise Database and Setup Admin account](#initialise-database-and-setup-admin-account)
* [Run the app](#run-the-app)
* [Database Management](#database-management)
* [Keeping your local instance up to date](#keeping-your-local-instance-up-to=date)
* [Running PieFed in production](#running-piefed-in-production)
* [Push notifications](#push-notifications)
* [Accepting donations](#stripe)
* [Testing and debugging](#testing)
* [Pre-requisites for Mac OS](#pre-requisites-for-mac-os)
* [Notes for Windows (WSL2)](#notes-for-windows-wsl2)        
* [Notes for Pip Package Management](#notes-for-pip-package-management)

<div id="minimum"></div>

## Minimum server requirements

 - Any OS that runs Python 3.10+
 - 2 CPU cores
 - 4 GB of RAM
 - 40 GB of storage (eventually)

If your server will be used by more than 10 people, double the CPU and RAM.

PieFed is quite frugal with storage usage but it will grow over time. After 18 months of operation PieFed.social uses 100 GB of space, for example.


<div id="choose-path"></div>

## Do you want this the easy way or the hard way?

### Easy way: docker

Docker can be used to create an isolated environment that is separate from the host server and starts from a consistent
configuration. While it is quicker and easier, it's not to everyone's taste.

[DOCKER INSTRUCTIONS ARE HERE](https://codeberg.org/rimu/pyfedi/src/branch/main/INSTALL-docker.md)

### Managed way: YunoHost

PieFed is available as an app for YunoHost, which offers an easy installation in a couple of clicks without any other setup hassle.

[PIEFED IN THE YUNOHOST APP STORE](https://apps.yunohost.org/app/piefed)

### Hard way: bare metal

Doing things this way will give you the ultimate customization that larger instances need. You will need to be more careful about
whether your OS is compatible with what PieFed needs:

#### Software requirements

 - Python 3.9+
 - PostgreSQL 13+
 - Redis 6.x


<div id="setup-database"></div>

## Setup Database

#### Install postgresql

PieFed should work on version 13.x or newer. If you have errors running `flask init-db` (don't run it now, later on), check your postrgesql version.

##### Install postgresql 16:

For installation environments that use `apt` as a package manager:

```bash
sudo apt update
sudo apt install libpq-dev postgresql
```

#### Create new DB user

Choose a username and password. To use 'pyfedi' for both:     
```bash
sudo -iu postgres psql -c "CREATE USER pyfedi WITH PASSWORD 'pyfedi';"
```

#### Create new database

Choose a database name, owned by your new user. For a database called and owned by 'pyfedi':      
```bash
sudo -iu postgres psql -c "CREATE DATABASE pyfedi WITH OWNER pyfedi;"
```

<div id="install-python-libraries"></div>

## Install Python Libraries

[Pre-requisites for Mac OS](#pre-requisites-for-mac-os)         
[Notes for Windows (WSL2)](#notes-for-windows-wsl2)        

For installation environments that use `apt` as a package manager:   
```bash
sudo apt install python3-pip python3-venv python3-dev python3-psycopg2
``` 


<div id="install-additional-requirements"></div>

## Install additional requirements

For installation environments that use 'apt' as a package manager:   

```bash
sudo apt install redis-server
sudo apt install git
sudo apt install tesseract-ocr
sudo apt install ffmpeg
```

Developers might want to use `ruff` as a pre-commit linter. Install it with `pip install ruff` then use `ruff check` to analyze code.
We have supplied a ruff.toml config file in the root of the project.

<div id="setup-pyfedi"></div>

## Setup PyFedi

* Clone PieFed

```bash
git clone https://codeberg.org/rimu/pyfedi.git
cd pyfedi
git checkout v1.7.x
```

Change the 'git checkout' line to be the latest release. Check the branch name to find what to use after 'checkout' by
going to https://codeberg.org/rimu/pyfedi and then clicking on the 'main' box:

![branch names](https://join.piefed.social/wp-content/uploads/2025/08/branch_names.png)

* set up and enter virtual environment

```bash
python3 -m venv ./venv
source venv/bin/activate
```

* Use pip to install requirements           

```bash
pip install wheel setuptools
pip install -r requirements.txt
```
(see [Notes for Windows (WSL2)](#windows-wsl2) if appropriate)        

<div id="setup-env-file"></div>

## Setup .env file

* Copy `env.sample` to `.env`
* Edit `.env` to suit your server.
* Using the same username, password, and database name as used when setting up database, set the connection up, something like this:
    ```
    DATABASE_URL=postgresql+psycopg2://username:password@localhost/database_name
    ```
    * Also change `SECRET_KEY` to some random sequence of numbers and letters.
    

### Extra info

* `SERVER_NAME` should be the domain of the site/instance. Use `127.0.0.1:5000` during development unless using ngrok. Just use the bare
domain name, without https:// on the front or a slash on the end.
* `CACHE_TYPE` can be `FileSystemCache` or `RedisCache`. `FileSystemCache` is fine during development (set `CACHE_DIR` to `/tmp/piefed` or `/dev/shm/piefed`)
while `RedisCache` **should** be used in production. If using `RedisCache`, set `CACHE_REDIS_URL` to `redis://localhost:6379/1` or `unix:///var/run/redis/redis.sock?db=1`. Visit https://yourdomain/testredis to check if your redis url is working.

* `STATE_REDIS_URL` (optional, defaults to `CACHE_REDIS_URL`) holds scraper bans, honeypot hits and rate-limit counters. If your cache Redis has a memory cap and evicts keys when full, point this at a Redis that does not, e.g. `redis://localhost:6379/3` on a Redis without `maxmemory`.

* `CELERY_BROKER_URL` is similar to `CACHE_REDIS_URL` but with a different number on the end: `redis://localhost:6379/0`.
 If using unix socket, try something like `CELERY_BROKER_URL='redis+socket:///var/run/redis/redis.sock?virtual_host=0'`

* `MAIL_*` is for sending email using a SMTP server. Leave `MAIL_SERVER` empty to send email using AWS SES instead. Set MAIL_FROM to a no-reply inbox.

* Set ERRORS_TO to an email address that will receive error reports. Only do this if debugging problems and you have MAIL_* set.

* `AWS_REGION` is the name of the AWS region where you chose to set up SES, if using SES. [SES credentials are stored in `~/.aws/credentials`](https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html). That file has a format like

    ```
    [default]
    aws_access_key_id = JKJHER*#KJFFF
    aws_secret_access_key = /jkhejhkrejhkre
    region=ap-southeast-2
    ```
    You can also [use environment variables](https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html#environment-variables) if you prefer.

* Test email sending by going to https://yourdomain/test_email. (after setting the FLASK_DEBUG environment variable to 1). It will try to send an email to the current user's email address.
If it does not work check the log file at logs/pyfedi.log for clues.

* BOUNCE_ADDRESS is where email bounces will go to. If BOUNCE_* is configured then all emails in that inbox
will be treated as bounces and deleted after extracting the email addresses in them. Use a dedicated inbox
for bounces, not a inbox you also use for other purposes.

* Set FLAG_THROWAWAY_EMAILS = 1 to see a warning on throwaway email addresses during registration approvals - https://piefed.social/post/758768

* Enable [image blocking](https://piefed.social/post/751901) by setting IMAGE_HASHING_ENDPOINT to the url of [a PDQ hashing instance](https://piefed.social/post/759065).

* If the home page is loading slowly, set PAGE_LENGTH to a lower number.

### Development mode

Setting `FLASK_DEBUG=1` in the `.env` file will enable the `<your-site>/dev/tools` page. It will expose some various testing routes as well. See the [testing section](#testing).

That page can be accessed from the `Admin` navigation drop down, or nav bar as `Dev Tools`. That page has buttons that can create/delete communities and topics. The communities and topics will all begin with "dev_".

Note that SSL is not a hard requirement for local testing or development. By including `HTTP_PROTOCOL='http'` in the `.env` file, some features will play a little nicer without SSL. This is not a teribly well-vetted workflow, so there might still be cases in which SSL is expected/required (such as S3 usage). This is primarily intended to ease development of basic features or UI changes.

<div id="initialise-database-and-setup-admin-account"></div>

## Initialise database, and set up admin account

```bash
export FLASK_APP=pyfedi.py
flask db upgrade
flask init-db
```

(choose a new username, email address, and password for your PyFedi admin account)

If `SERVER_NAME` is localhost or an IP address (such as `127.0.0.1:5000`), `flask init-db` stops: the admin account it
creates keeps that address in its ActivityPub URLs, even after `SERVER_NAME` changes, and other servers refuse what it
sends. For a test instance that will never federate, run `flask init-db --local-address`.

If you see an error message `ModuleNotFoundError: No module named 'flask_babel'` then use `venv/bin/flask` instead of `flask`
for all flask commands.

### Verify your configuration

After setting up your .env file and your database, you can verify your configuration is correct by running:

```bash
export FLASK_APP=pyfedi.py
source venv/bin/activate
flask config_check
```

This command will check your environment variables for proper format, test database and Redis connections, verify directory
permissions, and identify common configuration issues. Fix any errors reported before proceeding. For warnings you'll need to use
your judgement.

<div id="run-the-app"></div>

## Run the app    

```bash
flask run
```
(open web browser at http://127.0.0.1:5000)          
(log in with username and password from admin account)

For development purposes, that should be enough - see ./dev_notes.txt for a few more bits and pieces. Most of what follows is for running PieFed in production.

<div id="database-management"></div>

## Database Management

In future if you use git pull and notice some new files in `migrations/versions/*`, you need to do:    

```bash
source venv/bin/activate #if not already in virtual environment
flask db upgrade
```

#### For Database changes:

create a migration based on recent changes to `app/models.py`:

```bash
flask db migrate -m "users table"
```
     
run migrations:         
```bash
flask db upgrade
```

<div id="keeping-your-local-instance-up-to=date"></div>

## Keeping your local instance up to date

In a development environment, all you need to do is

```bash
git pull
flask db upgrade
```

In production, celery and flask run as background services so they need to be restarted manually. Run the `./scripts/deploy.sh` script
to easily restart services at the same time as pulling down changes from git, etc.

<div id="federation-during-development"></div>

## Federation during development

Federation doesn't work without SSL, without a domain name or without your server being accessible from outside your network. So, when running on http://127.0.0.1:5000 you have none of those.

The site will still run without federation. You can create local communities and post in them...

My way around this is to use ngrok.com, which is a quick and simple way to create a temporary VPN with a domain and SSL. The free plan comes with ephermeral domain names that change every few days, which will break federation, or one randomly-named static domain that will need re-launching every few days. $10 per month will get you https://yourwhatever.ngrok.app which won't change. 

Once you have ngrok working, edit the `.env` file and change the `SERVER_NAME` variable to your new domain name (all lower case).

<div id="running-piefed-in-production"></div>

## Running PieFed in production

Running PieFed in production relies on several additional packages that need to be installed.

```bash
source venv/bin/activate #if not already in virtual environment
pip3 install gunicorn celery
```

Copy `celery_worker.default.py` to `celery_worker.py`. Edit `DATABASE_URL` and `SERVER_NAME` to have the same values as in `.env`.

Edit `gunicorn.conf.py` and change `worker_tmp_dir` if needed.

You will want to [tune PostgreSQL](https://pgtune.leopard.in.ua/). [More on this](https://www.enterprisedb.com/postgres-tutorials/how-tune-postgresql-memory).
If you have more than 4 GB of RAM, consider [turning on 'huge pages'](https://www.percona.com/blog/why-linux-hugepages-are-super-important-for-database-servers-a-case-with-postgresql/)
also [see this](https://pganalyze.com/blog/5mins-postgres-tuning-huge-pages). Turn off JIT by adding `jit=off` to your postgresql config.

[PgBouncer](https://www.pgbouncer.org) can be helpful for instances with > 800 MAU.

To assess whether to accept a registration application it can be helpful to know the country of the applicant. If you are using
CloudFlare then add COUNTRY_SOURCE_HEADER='CF-IPCountry' to your .env. Otherwise, use [the ipinfo service](https://ipinfo.io/) - register with them to get an API token
and put it into your .env file (IPINFO_TOKEN).

If the search function is not returning any results, you need to [add some database triggers](https://codeberg.org/rimu/pyfedi/issues/358#issuecomment-2475019).

Enable the API for use by mobile apps by setting the ENABLE_ALPHA_API environment variable to 'true' (a string, with quotes).

To limit which domains can access the API, set the CORS_ALLOW_ORIGIN environment variable. This defaults to '*' (allowing requests from any origin) but can be set to a specific domain like 'https://example.com' for security.

<div id="background-services"></div>

### Background services

In production, Gunicorn and Celery need to run as background services:

#### Gunicorn

Create a new file:

```bash
sudo nano /etc/systemd/system/pyfedi.service
```

Add the following to the new file, altering paths as appropriate for your install location

```
[Unit]
Description=Gunicorn instance to serve PieFed application
After=network.target

[Service]
User=rimu
Group=rimu
WorkingDirectory=/home/rimu/pyfedi/
Environment="PATH=/home/rimu/pyfedi/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/usr/local/games:/snap/bin"
ExecStart=/home/rimu/pyfedi/venv/bin/gunicorn --config gunicorn.conf.py --preload pyfedi:app
ExecReload=/bin/kill -HUP $MAINPID
Restart=always


[Install]
WantedBy=multi-user.target
```
    

#### Celery

Create another file:

```bash
sudo nano /etc/systemd/system/celery.service
```

Add the following, altering as appropriate

```
[Unit]
Description=Celery Service
After=network.target

[Service]
Type=simple
User=rimu
Group=rimu
WorkingDirectory=/home/rimu/pyfedi
ExecStart=/bin/bash -c '. /etc/default/celeryd && exec "$CELERY_BIN" -A "$CELERY_APP" worker --loglevel="$CELERYD_LOG_LEVEL" $CELERYD_OPTS'
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Create another file:

```
sudo nano /etc/default/celeryd
```

Contents (change paths to suit):

```
# The names of the workers. This example creates two: worker1 serves the inbox and outbound delivery,
# worker2 the background queue (backfills, discovery sync, maintenance), so background work can never
# hold every slot while incoming activity waits.
CELERYD_NODES="worker1 worker2"

# The name of the Celery App, should be the same as the python file
# where the Celery tasks are defined
CELERY_APP="celery_worker.celery"

# Log and PID directories
CELERYD_LOG_FILE="/var/log/celery/%n%I.log"
CELERYD_PID_FILE="/dev/shm/celery/%n.pid"

# Log level
CELERYD_LOG_LEVEL=INFO

# Path to celery binary, that is in your virtual environment
CELERY_BIN=/home/rimu/pyfedi/venv/bin/celery
CELERYD_OPTS="--autoscale=5,1 -Q:worker1 celery,send -Q:worker2 background"
```

#### Enable and start background services

```bash
sudo systemctl enable pyfedi.service
sudo systemctl enable celery.service

sudo systemctl start pyfedi.service
sudo systemctl start celery.service
```

Check status of services:

```bash
sudo systemctl status pyfedi.service
sudo systemctl status celery.service
```

Inspect log files at:

* `/var/log/celery/*`
* `/var/log/nginx/*`
* `/your_piefed_installation/logs/pyfedi.log`

### Reverse Proxies

#### Nginx

You need a reverse proxy that sends all traffic to port 5000. Something like:

```
proxy_cache_path /dev/shm/nginx levels=1:2 keys_zone=mycache:20m max_size=1g inactive=100m;

upstream app_server {
    # fail_timeout=0 means we always retry an upstream even if it failed
    # to return a good HTTP response

    # for UNIX domain socket setups
    # server unix:/tmp/gunicorn.sock fail_timeout=0;

    # for a TCP configuration
    server 127.0.0.1:5000 fail_timeout=0;
    keepalive 2;
}

server {
    server_name piefed.social
    root /whatever

    keepalive_timeout 30;
    ssi off;

    location / {
        # Proxy all requests to Gunicorn
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Host $http_host;
        proxy_redirect off;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_pass http://app_server;
        ssi off;

        # Bypass cache for logged-in users
        set $no_cache 0;
        if ($http_cookie ~* "session=") {
            set $no_cache 1;
        }

        # Enable caching
        proxy_cache mycache;
        proxy_cache_bypass   $no_cache $http_cache_control;
        proxy_no_cache       $no_cache $http_cache_control;

        proxy_cache_valid any 0;    # default: don't override app TTLs

    }

    # Serve static files directly with nginx
    location /static/ {
        alias /whatever/app/static/;
        expires max;
        access_log off;
    }

    # Media uploads: the largest upload limit (max_video_upload_bytes, default 500 MiB) plus 10 MiB for the rest
    # of the form. nginx's M is MiB. PieFed refuses anything over its own per-request limit either way.
    client_max_body_size 510M;

}
```

**_The above is not a complete configuration_** - you will want to add more settings for SSL, etc. See also
https://codeberg.org/rimu/pyfedi/issues/136#issuecomment-1726739

Change the `proxy_cache_path` to `/var/cache/nginx` if you don't have much RAM.

Recommended anti-scraper (they use fake user agent strings) config:

```
    # Scrapers often use old user-agents
    if ($http_user_agent ~* "(Chrome/[0-9]{1,2}(?![0-9])|Firefox/[0-9]{1,2}(?![0-9])|Safari/([0-9]|1[0-4])(?![0-9]))") {
        return 403;
    }
    if ($http_user_agent ~* "(Opera/[0-9]|Presto/|MSIE|Trident/)") {
        return 403;
    }
```

#### Caddy

```
piefed.social {
        # Serve static files directly with caddy
        handle_path /static/* {
                root * /whatever/app/static/
                file_server
                header Cache-Control "max-age=31536000"
        }

        reverse_proxy :5000
}
```

### Cron tasks


To send email reminders about unread notifications, put this in a new file under `/etc/cron.d`

```
1 */6 * * * rimu cd /home/rimu/pyfedi && /home/rimu/pyfedi/scripts/email_notifs.sh
```

Change `/home/rimu/pyfedi` to the location of your installation and change `rimu` to the user that piefed runs as.

Once a week or so it's good to run `remove_orphan_files.sh` to save disk space:

```
5 4 * * 1 rimu cd /home/rimu/pyfedi && /home/rimu/pyfedi/scripts/remove_orphan_files.sh
```

One per day there are some maintenance tasks that PieFed needs to do (run it at a time of low usage):

```
5 2 * * * rimu cd /home/rimu/pyfedi && /home/rimu/pyfedi/scripts/daily.sh
```

Every minute PieFed will retry federation sending attempts that failed previously:

```
*/1 * * * * rimu cd /home/rimu/pyfedi && /home/rimu/pyfedi/scripts/send_queue.sh
```

The send_queue cron job is also needed to make scheduled posts publish themselves and a few other things. 
Do not skip this one!

Every 15 minutes PieFed counts how other servers answered what it sent, and tells the admins (a notification, and a
mail to `ERRORS_TO` when that is set) when one kind of server, or one server that used to accept, refuses it:

```
*/15 * * * * rimu cd /home/rimu/pyfedi && /home/rimu/pyfedi/scripts/check_deliveries.sh
```

Every hour PieFed expires relayed posts past their retention, deletes local copies of remote posts' images older
than the "Keep local copies of remote posts' images" setting (Admin > Misc), and removes video uploads from apps that
never became posts:

```
30 * * * * rimu cd /home/rimu/pyfedi && /home/rimu/pyfedi/scripts/expire_old_media.sh
```


### Email

Email can be sent either through SMTP or Amazon web services (SES). SES is faster but PieFed does not send much
email so it probably doesn't matter which method you choose.

#### AWS SES

PieFed uses Amazon's `boto3` module to connect to SES. Boto3 needs to log into AWS and that can be set up using a file
at `~/.aws/credentials` or environment variables. Details at https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html.

In your `.env` you need to set the AWS region you're using for SES. Something like `AWS_REGION = 'ap-southeast-2'`.

#### CDN

A CDN like Cloudflare is helpful for instances with more than a handful of users.

Some Cloudflare tips:

- Ensure you exclude the URL "/inbox" from the Cloudflare WAF [as shown here](https://join.piefed.social/wp-content/uploads/2024/10/disable-waf-on-inbox.png). If you don't do this there will be federation issues.
- Under Speed -> Optimization -> Content Optimization, turn everything off especially "Rocket Loader" to avoid JavaScript problems.
- Under Speed -> Optimization -> Protocol Optimization, turn off HTTP/3 to avoid problems with Firefox.
- Cloudflare's bot protection / AI scraper blocker tends to play havoc with the API, you'll have a much better time if you turn this off entirely, in Security -> Settings.

PieFed has the capability to automatically remove file copies from the Cloudflare cache whenever
 those files are deleted from the server. To enable this, set these variables in your `.env` file:

- `CLOUDFLARE_API_TOKEN` - go to https://dash.cloudflare.com/profile/api-tokens and create a "Zone.Cache Purge" token.
- `CLOUDFLARE_ZONE_ID` - this can be found in the right hand column of your Cloudflare dashboard in the API section.

If you do NOT use a CDN that does compression, add this to your nginx configuration:

```
    gzip on;
    gzip_types text/css application/javascript image/svg+xml;
    gzip_vary on;
```

#### S3 (object storage)

Over time images for user profile photos, image posts and link thumbnails will consume quite a lot of storage space so it is a good idea
to use a cheaper form of storage such as AWS S3 or Cloudflare R2. The S3 API is widely implemented by many providers and PieFed can
store media in any of them. Cloudflare does not charge egress fees so they are pretty good value. Wasabi is cheaper than Cloudflare
and AWS - see the [Wasabi setup tips](https://codeberg.org/rimu/pyfedi/src/branch/main/docs/Using%20Wasabi%20S3%20with%20Piefed.md).

To enable S3 storage you need to set these environment variables in your .env file:

 - S3_REGION = 'auto'
 - S3_BUCKET = 'piefed-media'
 - S3_ENDPOINT = 'https://something_something.r2.cloudflarestorage.com'
 - S3_PUBLIC_URL = 'media.piefed.social'
 - S3_ACCESS_KEY = 'xyz'
 - S3_ACCESS_SECRET = 'xyzxyz'

Cloudflare does not care about S3_REGION so it can be 'auto' but for AWS you should use something like us-east-1. All the
other values are shown to you during the setup of the space (often called the "bucket") on your S3 provider.

Test your S3 connection by going to https://yourinstance.tld/test_s3. If it crashes, something is wrong. If you see 'Ok' all is well.



#### SMTP

To use SMTP you need to set all the `MAIL_*` environment variables in you `.env` file. See `env.sample` for a list of them.

#### Testing email

You need to set `MAIL_FROM` in `.env` to some email address.

Also set an environment variable `FLASK_DEBUG` to '1' ( `export FLASK_DEBUG="1"` ).

Log into Piefed then go to https://yourdomain/test_email to trigger a test email. It will use SES or SMTP depending on
which environment variables you defined in .env. If `MAIL_SERVER` is empty it will try SES. Then if `AWS_REGION` is empty it'll
silently do nothing.


#### Log in with Google (OAuth)

You need to set these two environment variables:

 - GOOGLE_OAUTH_CLIENT_ID
 - GOOGLE_OAUTH_SECRET

The values for them are found by registering your instance with Google as 'an app'. Go to https://console.cloud.google.com/
to begin. Create a new project, enable the People API, go to APIs & Services > Credentials and create a new OAuth client ID.
Under "Authorized Redirect URIs", use `https://yourdomain.tld/auth/google_authorize`.

If the instance serves several domains, the login (Google, Discord or Mastodon) is offered on every one unless you
list the ones its app is set up for: `GOOGLE_OAUTH_FOR_DOMAINS`, `DISCORD_OAUTH_FOR_DOMAINS` or
`MASTODON_OAUTH_FOR_DOMAINS`, comma-separated (`yourdomain.tld,otherdomain.tld`). Each listed domain needs its own
redirect URIs in the provider's app (`/auth/<provider>_authorize` and `/auth/<provider>_connect_callback`); on the
others the button is hidden and those routes are not found.

#### Log in with LDAP

PieFed can connect to a LDAP server and use it in two different ways (you can enable one of the two, or both):

- read users
- write users

Either ways, you need to set the following environment variables:

```
LDAP_SERVER = 'ip address'
LDAP_PORT = 389
LDAP_USE_SSL = 0
LDAP_USE_TLS = 0
LDAP_BASE_DN = 'ou=users,dc=piefed,dc=social'
```

Then, depending on you use case, you can use the LDAP server to:

1. Read users: log people in using their LDAP credentials.

Set the following environment variables:

```
LDAP_READ_ENABLE = 1
LDAP_READ_USER_FILTER_LOGIN = '(uid={username})'
LDAP_READ_ATTR_USERNAME_LOGIN = 'uid'
LDAP_READ_ATTR_EMAIL_LOGIN = 'mail'
```

Test this out by going to `https://yourinstance.tld/test_ldap_login?user_name=something&password=something_else`

2. Write users: sync people info and credentials to the LDAP server so that other services can log in using the account
details they use on your instance. piefed.social uses this to let people log in to chat.piefed.social and
translate.piefed.social using their piefed.social account.

```
LDAP_WRITE_ENABLE = 1
LDAP_WRITE_BIND_DN = 'cn=admin,dc=piefed,dc=social'
LDAP_WRITE_BIND_PASSWORD = ''
LDAP_WRITE_USER_FILTER = '(uid={username})'
LDAP_WRITE_ATTR_USERNAME = 'uid'
LDAP_WRITE_ATTR_EMAIL = 'mail'
LDAP_WRITE_ATTR_PASSWORD = 'userPassword'
```

Test this out by going to `https://yourinstance.tld/test_ldap`

#### CMS

At /admin/pages there is a markdown-based CMS which you can use to add pages to your instance. Create one with the url
'privacy' to override the default privacy policy. Create one with the url 'about' and it will be appended to the existing about page.

All other urls have no special behaviour and will just display the page.

**See https://codeberg.org/rimu/pyfedi/src/branch/main/docs/Admin%20documentation.md for a guide to various admin settings.**

---

<div id="push-notifications"></div>

## Push notifications

To have realtime popup notifications your instance needs to run another service using systemd, similar to the pyfedi service from earlier.

Create a file called `/etc/systemd/system/piefed-notifs.service`:

```
[Unit]
Description=Uvicorn service to serve PieFed notifications
After=network.target

[Service]
User=rimu
Group=rimu
WorkingDirectory=/home/rimu/pyfedi/
Environment="PATH=/home/rimu/pyfedi/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/usr/local/games:/snap/bin"
ExecStart=/home/rimu/pyfedi/venv/bin/uvicorn fastapi_server:app --host 0.0.0.0 --port 8000
ExecReload=/bin/kill -HUP $MAINPID
Restart=always

KillSignal=SIGTERM
TimeoutStopSec=5
KillMode=control-group


[Install]
WantedBy=multi-user.target
```

This is basically the same as the pyfedi.service file from earlier, with a different ExecStart and a couple of extras.

Then enable it:

```bash
sudo systemctl enable piefed-notifs.service

sudo systemctl start piefed-notifs.service
```

Check status of service:

```bash
sudo systemctl status piefed-notifs.service
```

You need to configure Nginx on the main PieFed app server to proxy requests to /notifications/stream through to the piefed-notifs service.

To do that, add this to your nginx config:

```
upstream notif_server {
    server 127.0.0.1:8000 fail_timeout=0;
    keepalive 6000;
}
```

also, within the `server` block:

```
    location /notifications/stream {
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header Host $http_host;
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_pass http://notif_server;

            # Disable buffering and allow long-lived connections
            proxy_buffering off;
            proxy_cache off;
            proxy_redirect off;
            proxy_read_timeout 3600s;
            proxy_send_timeout 3600s;
            send_timeout 3600s;

            # For nginx event-based connection handling
            chunked_transfer_encoding on;
            keepalive_requests 10000;

            # Disable Nginx response buffering (important!)
            gzip off;
            tcp_nopush on;
   }

```

If you use the Live view of the microblogs community, proxy its stream the same way, also within the `server` block:

```
    location = /live/stream {
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header Host $http_host;
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_pass http://notif_server;

            proxy_buffering off;
            proxy_cache off;
            proxy_redirect off;
            proxy_read_timeout 3600s;
    }
```

Without it, the Live view still works by polling every 15 seconds.

In .env, set the `NOTIF_SERVER` environment variable to the same url as your instance, e.g. `NOTIF_SERVER = 'https://piefed.social'` 
(no slash on the end, https:// on the start).

The piefed-notifs service also significantly improves the efficiency of federation if your instance has busy local communities.


### Mastodon streaming (optional)

Mastodon and Pixelfed apps signed in to PieFed poll for new posts and notifications. To give them live updates,
run the streaming process and tell apps where it is (design: `docs/superpowers/specs/2026-11-07-mastodon-client-api-design.md` §9).

1. **The process.** One uvicorn process beside gunicorn, with the same `.env` as the web app, under whatever supervises
   your other PieFed processes (Docker: compose's `streaming` service, which runs `entrypoint_streaming.sh`):

   ```
   uvicorn --factory app.mastodon.streaming.asgi:create --host 127.0.0.1 --port 4000 \
       --ws-ping-interval 20 --ws-ping-timeout 20 --ws-max-size 4096 --no-access-log
   ```

   Bind it to `127.0.0.1` (the entrypoint's default; `STREAMING_HOST` changes it) or a private interface: only the
   reverse proxy may reach it. It believes `X-Forwarded-For` (or `TRUSTED_CLIENT_IP_HEADER`) only from
   `STREAMING_TRUSTED_PROXIES` (default `127.0.0.1,::1`; compose's service sets the private ranges its network uses),
   taking the right-most address that is not one of them; from any other peer it counts the peer's own address.
   It holds every app's connection in one event loop and runs PieFed's own checks in `STREAMING_THREADS` threads (4),
   each with its own database connection: count them in Postgres's `max_connections`. Gunicorn's workers are not used.
2. **The reverse proxy.** `/api/v1/streaming` and everything under it go to that process, with WebSocket upgrade and no
   buffering, on every domain the site answers on. Caddy (the repo's `Caddyfile`) needs only
   `handle /api/v1/streaming* { reverse_proxy streaming:4000 { flush_interval -1 } }`. nginx, in the `server` block:

   ```
       location /api/v1/streaming {
               proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
               proxy_set_header X-Forwarded-Proto $scheme;
               proxy_set_header Host $http_host;
               proxy_http_version 1.1;
               proxy_set_header Upgrade $http_upgrade;
               proxy_set_header Connection "upgrade";
               proxy_pass http://127.0.0.1:4000;
               proxy_buffering off;
               proxy_read_timeout 3600s;
               proxy_send_timeout 3600s;
       }
   ```

   The proxy must pass the Host header (tokens belong to the domain they were issued on) and append the client's
   address to `X-Forwarded-For` (connections are capped per address).
3. **Turn it on.** Set `STREAMING_URL` in `.env` and restart the web app: `wss://your-domain.tld`, or `wss://{domain}`
   on a site with several domains (each names its own). The instance documents then give apps the URL; onion domains
   never do. Leave it empty (the default) and apps poll as before; the process then answers 404.

Limits, each an environment variable: `STREAMING_MAX_PER_IP` (16 connections from one client address),
`STREAMING_MAX_PER_USER` (8 per account), `STREAMING_MAX_CONNECTIONS` (2000 in all), `STREAMING_QUEUE` (100 messages
waiting per connection; an app further behind is disconnected and catches up over the API), `STREAMING_BACKLOG` (1000
events waiting to be checked; more are dropped and logged), `STREAMING_IDLE_SECONDS` (300: a WebSocket subscribed to
nothing that long is closed). Every stream needs a signed-in person's token. `GET /api/v1/streaming/health` answers `OK`.

---

<div id="stripe"></div>

## Accepting donations

Admins with the `manage monetization` permission manage donations at **Admin > Payments**. What they add appears at `/donations`.

The simplest way is **Add link**: a button leading to your Patreon, Ko-fi, Liberapay or any other page. No money passes through
your site, and it needs no setup. Links also appear on onion domains unless you limit them to chosen domains.

Stripe takes payments on your site's behalf, as described below. Logged-out visitors can make one-off donations, but need an
account to subscribe. On a private instance, `/donations` asks them to log in first.

### Accepting donations through Stripe

Stripe is connected on a running site, at **Admin > Payments**. Whoever does this needs the `manage monetization` permission.

1. Run `flask generate-payment-key` and put the result in your .env as `PAYMENT_SECRETS_KEY`, then restart. It encrypts provider
   credentials in the database. Back it up apart from your database backups. Losing it means entering the credentials again: no
   payment data is lost. To rotate it, put the new key first, comma separated: `new,old`.
2. On the Payments page, enter your Stripe secret key and webhook signing secret. They can be replaced but never shown again.
3. In the Stripe dashboard, set up a webhook to the address shown on that page, sending the events listed there.
4. On the same page, add an offer for each Stripe price you want to offer. Its amount, currency and interval are read from Stripe.

Members find the offers at `/donations`, which is also where they cancel. Stripe is never offered on an onion domain.

If your .env still has the old `STRIPE_*` and `WEBHOOK_SIGNING_SECRET` variables, your site keeps working from them, and your two
plans and your existing donors have carried over. Use **Import from the environment** on the Payments page to move them into the
database, then add the new webhook events in the Stripe dashboard. Those variables stop being read in a later release.

### Accepting crypto through BTCPay Server

You run your own [BTCPay Server](https://btcpayserver.org) and connect it at **Admin > Payments**. `PAYMENT_SECRETS_KEY` must be set
first, as for Stripe.

1. In BTCPay Server, create a store and an API key with the permissions the Payments page lists.
2. On the Payments page, enter the server's address, the store ID and the API key.
3. In BTCPay Server, add a webhook to the address the Payments page shows, sending the events it lists, and enter its secret here.
4. Add an offer. You set its amount here, in this site's one currency, and BTCPay works out the crypto price on each invoice.

Nothing renews by itself. A subscription here is a period paid for in advance: 30 days for a month, 365 for a year. The member
pays again to extend it, and any time left carries over. They get one email 7 days before it runs out, and the date is on
`/donations`.
A payment counts once BTCPay marks the invoice settled, which depends on your store's confirmation setting. Refunds are made in
BTCPay Server, and only an invoice marked invalid there shows as refunded in the ledger.

BTCPay is offered on an onion domain only if you enter its `.onion` address too.

### Accepting payments through PayPal

1. In the PayPal developer dashboard, create an app, and enter its client ID and secret at **Admin > Payments**. Tick the sandbox box
   to try it with test money first. `PAYMENT_SECRETS_KEY` must be set.
2. In that app, add a webhook to the address the Payments page shows, sending the events it lists, and enter its webhook ID.
3. Add an offer: a PayPal plan ID for a subscription, or an amount for a one-off donation. A plan with a trial, a setup fee or added
   tax can't be used, as its payments wouldn't match its price.

Members cancel at `/donations`. On a paid domain they keep access until their next billing date. A subscription PayPal suspends
after failed payments counts as ended, and the member subscribes again. Only a whole refund shows as refunded in the ledger. PayPal
is never offered on an onion domain.

**This has not been run against PayPal, even its sandbox.** Run a sandbox payment, a renewal and a refund, and check they appear in the
ledger, before taking real payments.

### Private and paid domains

Each domain other than the first has its own **Settings** page at **Admin > Domains**. The default domain's "require login to browse"
is still the private instance setting in the site's settings.

**Require login to browse:** logged-out visitors can reach only the login and registration pages, `/about`, `/privacy` and CMS pages.
That includes API calls, which need a token. Only a domain that doesn't federate can turn this on, so a private domain has to be
added with **Federates** off: what has federated has already left this server.

**Paid registration** needs a subscription offer on that domain, so a provider must be connected first: Stripe, BTCPay Server or PayPal. It
can't be used on the primary domain. On an onion domain it needs BTCPay Server with an `.onion` address.

- Someone signing up goes to the provider's page. Their account can't log in until the provider's webhook confirms the payment, and
  no email is sent before then. Coming back from the provider's page confirms nothing.
- An unpaid account is removed after 48 hours, and its name is free again. Until then, logging in with its password leads back to
  payment.
- OAuth, LDAP, referral codes, application questions and API registration don't apply on a paid domain. Setting the site's
  registration mode to Closed still closes it.
- A member who cancels keeps access until the end of the period they paid for.
- When a subscription ends, access continues for the domain's grace period, 7 days unless you change it. After that the member can
  only renew, export their settings, delete their account or log out, and any API token or RSS token stops working. Nothing is
  deleted, and renewing restores access at once. Admins, and accounts that never held a plan there, are never affected.

---

<div id="testing"></div>

## Testing and debugging

### Logs

Check these locations for interesting error messages:

 - logs/pyfedi.log
 - /var/log/celery/*.log

There are a few urls you can go to which will test things out and report a result or log an error. You need the FLASK_DEBUG environment
variable set to 1 for these to work.

 - https://yourinstance.tld/test_s3 - tests your S3 config
 - https://yourinstance.tld/test_email - tests email sending
 - https://yourinstance.tld/test_redis - tests the connection to redis

You can also run `flask config_check` to validate your configuration and identify potential issues with environment variables, database connections, and file permissions.

---

<div id="pre-requisites-for-mac-os"></div>

## Pre-requisites for Mac OS

#### Install Python Version Manager (pyenv)
see this site: https://opensource.com/article/19/5/python-3-default-mac
    
```bash
brew install pyenv
```

#### Install Python3 version and set as default (with pyenv) 

```bash
pyenv install 3.8.6
pyenv global 3.7.3
```

Note..
You may see this error when running `pip install -r requirements.txt` in regards to psycopg2:
    
    ld: library not found for -lssl
    clang: error: linker command failed with exit code 1 (use -v to see invocation)
    error: command 'clang' failed with exit status 1

If this happens try installing openssl...
Install openssl with brew install openssl if you don't have it already.
    
`brew install openssl`
    
Add openssl path to LIBRARY_PATH :
    
    export LIBRARY_PATH=$LIBRARY_PATH:/usr/local/opt/openssl/lib/
    
---

<div id="notes-for-windows-wsl2"></div>

## Notes for Windows (WSL 2 - Ubuntu 22.04 LTS - Python 3.9.16)

**Important:**
    Python 3.14+ may cause some package or compatibility errors. If you are having issues installing packages from
    `requirements.txt`, try using Python 3.9 instead with `pyenv` (https://github.com/pyenv/pyenv).
    Follow all the setup instructions in the pyenv documentation and setup Python 3.9.
    If you are getting installation errors or missing packages with pyenv, run 

```bash
sudo apt-update
sudo apt install build-essential libssl-dev zlib1g-dev libbz2-dev libreadline-dev libsqlite3-dev curl libncursesw5-dev xz-utils tk-dev libxml2-dev libxmlsec1-dev libffi-dev liblzma-dev llvm
```
---

#### Install Python 3, pip, and venv

```bash
sudo apt-get update
sudo apt-get upgrade
sudo apt-get install python3 python3-pip ipython3 libpq-dev python3-psycopg2 python3-dev build-essential redis-server
sudo apt-get install python3-venv
```

#### Setup venv first before installing other packages
**Note: **
    (Replace <3.9> with your version number if you are using another version of Python, 
    e.g. 'sudo apt-get install python3.10-venv' for Python 3.10. Repeat for the rest of the instructions below.)

```bash
python3.9 -m venv ./venv
source venv/bin/activate
```

Make sure that your venv is also running the correct version of pyenv. You may need to re-setup venv if you setup venv before pyenv.

Follow the package installation instructions above to get the packages

```bash
python3.9 -m pip install --upgrade pip setuptools wheel
pip install -r requirements.txt
```

<div id="notes-for-pip-package-management"></div>

---

## Notes for Pip Package Management:

make sure you have `wheel` installed:
```bash
pip install wheel
```
    
install packages from a file:
```bash
pip install -r requirements.txt
```

dump currently installed packages to file:
```bash
pip freeze > /tmp/installed.txt   # then hand-merge; see the warning below
```

> **Do not run `pip freeze > requirements.txt`.** `requirements.txt` is the
> production install -- the Dockerfile's `builder` stage, `deploy.sh` and the
> instructions above all use it -- and a freeze of a development venv writes
> the TEST dependencies into it as well. Those live in `requirements-test.txt`
> and must stay there: `atheris` publishes no aarch64 wheel, so an entry for it
> in `requirements.txt` makes `pip install -r requirements.txt` try to build it
> from source and fail outright on any ARM64 host. A freeze also pins every
> transitive dependency, which is not how either file is written.
>
> To add a production dependency, add the one line to `requirements.txt`. To add
> a test dependency, add it to `requirements-test.txt`.
> `tests/test_requirements_split.py` fails if a test dependency ends up in the
> production file.

upgrade a package:
```bash
pip install --upgrade <package_name>
```

## Developers

See dev_notes.md and https://join.piefed.social/docs/developers/
