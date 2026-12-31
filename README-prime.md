# À Bâbord Prime — atelier privé 0.8
Interface et API devant le moteur 0.7 existant, pour les projets, les médias, les enregistrements, le montage et les exports. Les fichiers ne sont pas publiés. Le code se déploie sur Railway avec Dockerfile.prime. Un volume /data est indispensable pour conserver données et projets après redémarrage.
- PRIME_ACCESS_KEY : secret d'au moins 16 caractères, choisi dans Railway. Connexion navigateur utilisateur **prime**, mot de passe secret ; API Authorization Bearer. Sans secret, le service est verrouillé.
- PRIME_PUBLIC_URL : adresse HTTPS du service, sans slash final.
- GOOGLE_CLIENT_ID et GOOGLE_CLIENT_SECRET : client OAuth web Google, URI autorisée PRIME_PUBLIC_URL/api/drive/callback. Le consentement Drive est demandé au propriétaire. Vérification du compte configuré par PRIME_DRIVE_EMAIL et du dossier privé PRIME_DRIVE_FOLDER avant transfert. L'application n'utilise le périmètre Drive que pour écrire dans ce dossier.
- PRIME_CACHE_QWEN, PRIME_CACHE_CHATTERBOX, PRIME_VOIX_FREDERICK, PRIME_VOIX_SHA256, PRIME_VOIX_DEBUT et PRIME_VOIX_DUREE : modèles et référence privée installés hors dépôt. Ne jamais déposer la voix ni les secrets dans GitHub. Les modèles ne sont pas inclus dans le conteneur léger.
- La file est persistée dans SQLite. Après une interruption du service, relancer les tâches à partir de leur statut.
- Importer un lot .prime.zip produit par Charlie ou créer un montage depuis l'interface. Téléchargements réservés aux sources et bandes-son autorisées ; les plateformes peuvent bloquer les serveurs.
- Les studios Signal et SpessaSynth restent hébergés sur leurs services existants.
