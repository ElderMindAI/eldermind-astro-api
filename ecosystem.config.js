// Proces PM2 dla publicznego API. Uruchamiany na VPS obok czterech innych.
//
// UWAGA przy restartach: na tej maszynie stoi takze `wedding-backend`, czyli
// cudzy projekt obslugujacy zywe potwierdzenia obecnosci na weselu. NIGDY
// `pm2 restart all` - zawsze z nazwa.
module.exports = {
  apps: [
    {
      name: "eldermind-astro-api",
      cwd: "/var/www/eldermind-astro-api",
      script: ".venv/bin/uvicorn",
      // Jeden worker celowo. VPS ma JEDEN vCPU, a praca jest CPU-bound: drugi
      // worker nie przyspieszylby niczego, tylko podwoil zuzycie pamieci
      // i zdublowal cache w pamieci procesu. Skalowanie poziome ma sens
      // dopiero po migracji na wiecej rdzeni (plan 2.5).
      //
      // Bez --reload: reloader przekazuje gniazdo procesowi potomnemu, wiec
      // restart przez PM2 zostawialby dziecko trzymajace port i serwis
      // serwowalby stara konfiguracje.
      args: "app.main:app --host 127.0.0.1 --port 8010 --workers 1",
      interpreter: "none",
      env: { PYTHONUNBUFFERED: "1" },
      instances: 1,
      exec_mode: "fork",
      autorestart: true,
      // Zmierzone 122 MB po obciazeniu (5f rejestru). 400 MB to zapas na
      // cache i szczyty, a jednoczesnie bezpiecznik: gdyby cache zaczal
      // rosnac bez ograniczen, proces zostanie zrestartowany, zamiast
      // doprowadzic kernel do zabicia losowego innego serwisu.
      max_memory_restart: "400M",
      error_file: "/var/log/eldermind-astro-api/err.log",
      out_file: "/var/log/eldermind-astro-api/out.log",
      log_date_format: "YYYY-MM-DD HH:mm:ss Z",
    },
    {
      // Skany tranzytowe. OSOBNY proces i OSOBNA kolejka, nie `reports`.
      //
      // Osobny proces, bo skan to ~932 ms litego CPU na tej maszynie - 25x
      // koszt wszystkich osmiu systemow razem. W procesie API zatrzymywalby
      // wszystkie pozostale zadania, lacznie z /health.
      //
      // Osobna kolejka, bo w `reports` stoja generowania raportow trwajace
      // minuty (rundy do LLM). Skan tranzytow zakolejkowany za raportem
      // czekalby minuty na 932 ms pracy.
      name: "eldermind-astro-worker",
      cwd: "/var/www/eldermind-astro-api",
      script: ".venv/bin/rq",
      args: "worker transits --url redis://127.0.0.1:6379/4",
      interpreter: "none",
      env: { PYTHONUNBUFFERED: "1" },
      instances: 1,
      exec_mode: "fork",
      autorestart: true,
      // Wiecej niz API, bo worker trzyma w pamieci silnik i wynik skanu.
      max_memory_restart: "300M",
      error_file: "/var/log/eldermind-astro-api/worker-err.log",
      out_file: "/var/log/eldermind-astro-api/worker-out.log",
      log_date_format: "YYYY-MM-DD HH:mm:ss Z",
    },
  ],
};
