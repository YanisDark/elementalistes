# modules/leveling_system.py
import discord
from discord.ext import commands, tasks
from discord import app_commands
import asyncio
import aiosqlite
from datetime import datetime, timedelta
import os
from typing import Optional, Dict, List, Tuple
import json
import math
import stat
from .rate_limiter import get_rate_limiter

class LevelingSystem(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        
        # Créer le dossier data s'il n'existe pas
        data_dir = "data"
        if not os.path.exists(data_dir):
            os.makedirs(data_dir, exist_ok=True)
            print(f"📁 Dossier {data_dir} créé")
        
        self.db_path = os.path.join(data_dir, "leveling_system.db")
        self.db_ready = False
        self.rate_limiter = get_rate_limiter()
        
        print(f"🔧 LevelingSystem.__init__() - db_ready: {self.db_ready}")
        
        # Configuration
        self.config = {
            # EXP Configuration
            "exp_per_message": 22,
            "exp_per_voice_minute": 16,
            "message_cooldown": 60,  # seconds
            
            # Blacklisted channels (no EXP)
            "blacklisted_channels": [
                int(os.getenv('COMMANDES_CHANNEL_ID', 0)),
                int(os.getenv('LOGS_CHANNEL_ID', 0)),
                int(os.getenv('COMMANDES_ADMIN_CHANNEL_ID', 0))
            ],
            
            # Role multipliers {role_id: multiplier bonus (without the base 1)}
            "role_multipliers": {
                int(os.getenv('DIVINATEUR_ROLE_ID', 0)): 0.5,   # 1.5x total
                int(os.getenv('BUMP_ROLE_ID', 0)): 0.1,         # 1.2x total
                int(os.getenv('WEEKLY_VOICE_CHAMPION_ROLE_ID', 0)): 0.2,  # 1.2x total
                int(os.getenv('WEEKLY_MESSAGE_CHAMPION_ROLE_ID', 0)): 0.2  # 1.2x total
            },
            
            # Level rewards - Permanent roles (can't be lost to inactivity)
            "level_rewards": {
                1: 1345482254364704870,   # Sous fifre
                5: 1345483379700924537,   # Nomade
                20: 1345483269554180157,  # Citadin
                40: 1345483217209266267,  # Visionnaire
                60: 1345483167704023094,  # Héraut
            },
            
            # Maintainable roles - roles that are removed if user becomes inactive
            "maintainable_roles": {
                80: int(os.getenv('ARTIST_ROLE_ID', 0)),      # Level 80 - Artiste
                90: int(os.getenv('HONOURED_ROLE_ID', 0))     # Level 90 - Honoré
            },
            
            # Weekly rewards
            "weekly_voice_champion_role": int(os.getenv('WEEKLY_VOICE_CHAMPION_ROLE_ID', 0)),
            "weekly_message_champion_role": int(os.getenv('WEEKLY_MESSAGE_CHAMPION_ROLE_ID', 0)),
            
            # Inactivity settings
            "inactivity_warning_weeks": 2,
            "inactivity_penalty_weeks": 3,
            "inactivity_fallback_level": int(os.getenv('INACTIVITY_FALLBACK_LEVEL', 75)),  # Level to drop to
            
            # Reward messages (configurable)
            "reward_messages": {
                1: "🌟 {user} gagne son premier niveau et devient **Sous-fifre** ! Les choses commencent...",
                5: "⚡ {user} est désormais un **Nomade** ! Observe tes nouveaux avantages dans <#1346134909701324905>",
                20: "🔥 {user} est maintenant un **Citadin** ! Profite bien ! (<#1346134909701324905>)!",
                40: "💎 {user} devient un **Visionnaire** ! Plus rien n'a de secrets pour toi ! (<#1346134909701324905>)",
                60: "👑 {user} est exceptionnel et devient un **Héraut**, le plus haut rang permanent ! (<#1346134909701324905>)",
            },
            
            # Maintainable role messages for DM notifications
            "maintainable_role_messages": {
                80: "🏆 **Félicitations !** Tu as atteint le niveau 80 et tu as obtenu le rôle **Artiste** ! Tu peux contacter le staff afin que ceux-ci te fassent un emoji personnalisé de ton choix. N'oublie pas d'être actif, sinon tu pourrais perdre ce rôle !",
                90: "🌟 **Incroyable !** Tu es maintenant niveau 90 avec le rôle de **Honoré** ! Tu peux contacter le staff afin que celui-ci te fassent un rôle gradient personnalisé ! N'oublie pas d'être actif, sinon tu pourrais perdre ce rôle !"
            }
        }
        
        # Cache pour les cooldowns et temps vocal
        self.message_cooldowns = {}
        self.voice_times = {}
        
        # Tracker des tâches pour éviter les doublons
        self.tasks_started = False
        
    async def cog_load(self):
        """Appelé quand le cog est chargé - Initialise le système"""
        print("🔧 cog_load() appelé - Début de l'initialisation...")
        
        # Initialiser la base de données immédiatement
        await self.setup_database()
        
        if self.db_ready:
            print("✅ Base de données prête, démarrage des tâches...")
            try:
                if not self.tasks_started:
                    self.voice_exp_task.start()
                    self.weekly_reset_task.start()
                    self.inactivity_check_task.start()
                    self.tasks_started = True
                    print("✅ Toutes les tâches démarrées avec succès")
            except Exception as e:
                print(f"❌ Erreur démarrage tâches: {e}")
        else:
            print("❌ Base de données non prête")
        
    async def cog_unload(self):
        """Nettoie les ressources lors du déchargement"""
        print("🔄 Déchargement du cog LevelingSystem...")
        
        # Arrêter les tâches
        if hasattr(self, 'voice_exp_task') and not self.voice_exp_task.done():
            self.voice_exp_task.cancel()
            print("✅ Tâche voice_exp_task arrêtée")
        
        if hasattr(self, 'weekly_reset_task') and not self.weekly_reset_task.done():
            self.weekly_reset_task.cancel()
            print("✅ Tâche weekly_reset_task arrêtée")
        
        if hasattr(self, 'inactivity_check_task') and not self.inactivity_check_task.done():
            self.inactivity_check_task.cancel()
            print("✅ Tâche inactivity_check_task arrêtée")
        
        # Nettoyer les caches
        self.message_cooldowns.clear()
        self.voice_times.clear()
        
        # Marquer les tâches comme non démarrées
        self.tasks_started = False
        
        print("✅ Cog LevelingSystem déchargé proprement")

    async def setup_database(self):
        """Configure la base de données SQLite locale et crée les tables"""
        try:
            print(f"🔧 Setup database - Chemin: {self.db_path}")
            print(f"📁 Répertoire de travail: {os.getcwd()}")
            print(f"🔍 Chemin complet DB: {os.path.abspath(self.db_path)}")
            
            # Vérifier les permissions du répertoire
            db_dir = os.path.dirname(os.path.abspath(self.db_path))
            print(f"📂 Répertoire DB: {db_dir}")
            
            if not os.path.exists(db_dir):
                print(f"📁 Création du répertoire {db_dir}")
                os.makedirs(db_dir, exist_ok=True)
            
            # Vérifier les permissions
            if os.access(db_dir, os.W_OK):
                print("✅ Permissions d'écriture OK")
            else:
                print("❌ Pas de permissions d'écriture")
                return
            
            # Test de connexion simple
            print("🔍 Test de connexion à aiosqlite...")
            async with aiosqlite.connect(self.db_path) as db:
                result = await db.execute("SELECT 1")
                row = await result.fetchone()
                print(f"✅ Test de connexion réussi: {row}")
                
                # Vérifier si des données existent déjà
                try:
                    cursor = await db.execute("SELECT COUNT(*) FROM user_levels")
                    count = await cursor.fetchone()
                    print(f"📊 Utilisateurs existants dans la DB: {count[0] if count else 0}")
                except:
                    print("📊 Table user_levels n'existe pas encore")
                
                # Test d'écriture
                await db.execute("CREATE TABLE IF NOT EXISTS test_table (id INTEGER)")
                await db.execute("INSERT INTO test_table (id) VALUES (1)")
                await db.execute("DROP TABLE test_table")
                await db.commit()
                print("✅ Test d'écriture réussi")
                
                # Créer les vraies tables
                print("🔧 Création des tables...")
                
                # Table des utilisateurs et niveaux
                await db.execute("""
                    CREATE TABLE IF NOT EXISTS user_levels (
                        user_id INTEGER PRIMARY KEY,
                        total_exp INTEGER DEFAULT 0,
                        exp INTEGER DEFAULT 0,
                        level INTEGER DEFAULT 0,
                        total_messages INTEGER DEFAULT 0,
                        voice_time INTEGER DEFAULT 0,
                        bumps_count INTEGER DEFAULT 0,
                        weekly_message_exp INTEGER DEFAULT 0,
                        weekly_voice_exp INTEGER DEFAULT 0,
                        last_message_time TEXT,
                        last_voice_time TEXT,
                        last_activity_time TEXT,
                        inactivity_warning_sent TEXT,
                        inactivity_penalty_warning_sent TEXT,
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                
                # Ajouter les nouvelles colonnes si elles n'existent pas
                columns_to_add = [
                    ("total_exp", "INTEGER DEFAULT 0"),
                    ("weekly_message_exp", "INTEGER DEFAULT 0"),
                    ("weekly_voice_exp", "INTEGER DEFAULT 0"),
                    ("last_voice_time", "TEXT"),
                    ("last_activity_time", "TEXT"),
                    ("inactivity_warning_sent", "TEXT"),
                    ("inactivity_penalty_warning_sent", "TEXT"),
                    ("bumps_count", "INTEGER DEFAULT 0")
                ]
                
                for column_name, column_type in columns_to_add:
                    try:
                        await db.execute(f"ALTER TABLE user_levels ADD COLUMN {column_name} {column_type}")
                        print(f"➕ Colonne {column_name} ajoutée")
                    except Exception as e:
                        if "duplicate column name" not in str(e).lower():
                            print(f"⚠️ Erreur ajout colonne {column_name}: {e}")
                
                # Table des récompenses obtenues
                await db.execute("""
                    CREATE TABLE IF NOT EXISTS user_rewards (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER,
                        level_reached INTEGER,
                        role_id INTEGER,
                        reward_type TEXT DEFAULT 'level',
                        obtained_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (user_id) REFERENCES user_levels(user_id) ON DELETE CASCADE
                    )
                """)
                
                try:
                    await db.execute("ALTER TABLE user_rewards ADD COLUMN reward_type TEXT DEFAULT 'level'")
                    print("➕ Colonne reward_type ajoutée à user_rewards")
                except:
                    pass
                
                # Table des champions hebdomadaires
                await db.execute("""
                    CREATE TABLE IF NOT EXISTS weekly_champions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        week_start TEXT,
                        week_end TEXT,
                        voice_champion_id INTEGER,
                        message_champion_id INTEGER,
                        voice_exp INTEGER DEFAULT 0,
                        message_exp INTEGER DEFAULT 0,
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                
                # Index pour performances
                indexes = [
                    "CREATE INDEX IF NOT EXISTS idx_user_levels_total_exp ON user_levels(total_exp DESC)",
                    "CREATE INDEX IF NOT EXISTS idx_user_levels_weekly_voice ON user_levels(weekly_voice_exp DESC)",
                    "CREATE INDEX IF NOT EXISTS idx_user_levels_weekly_message ON user_levels(weekly_message_exp DESC)",
                    "CREATE INDEX IF NOT EXISTS idx_user_levels_activity ON user_levels(last_activity_time DESC)",
                    "CREATE INDEX IF NOT EXISTS idx_user_rewards_user_id ON user_rewards(user_id)",
                    "CREATE INDEX IF NOT EXISTS idx_weekly_champions_week ON weekly_champions(week_start)"
                ]
                
                for index_sql in indexes:
                    await db.execute(index_sql)
                
                await db.commit()
                print("✅ Tables et index créés avec succès")
                
                # Vérifier à nouveau les données après création
                try:
                    cursor = await db.execute("SELECT COUNT(*) FROM user_levels")
                    count = await cursor.fetchone()
                    print(f"📊 Utilisateurs après setup: {count[0] if count else 0}")
                except Exception as e:
                    print(f"❌ Erreur vérification finale: {e}")
                
            print("✅ Base de données SQLite initialisée avec succès")
            self.db_ready = True
            print(f"🎯 db_ready défini à: {self.db_ready}")
            
        except Exception as e:
            print(f"❌ ERREUR CRITIQUE lors de l'initialisation de la base de données")
            print(f"❌ Type d'erreur: {type(e).__name__}")
            print(f"❌ Message: {str(e)}")
            print(f"❌ Args: {e.args}")
            import traceback
            print(f"❌ Traceback: {traceback.format_exc()}")
            self.db_ready = False

    def get_week_start(self, date: datetime = None) -> datetime:
        """Retourne le début de la semaine (lundi)"""
        if date is None:
            date = datetime.now()
        
        days_since_monday = date.weekday()
        week_start = date - timedelta(days=days_since_monday)
        return week_start.replace(hour=0, minute=0, second=0, microsecond=0)

    def get_week_end(self, date: datetime = None) -> datetime:
        """Retourne la fin de la semaine (dimanche)"""
        week_start = self.get_week_start(date)
        return week_start + timedelta(days=6, hours=23, minutes=59, seconds=59)

    async def get_user_data(self, user_id: int) -> Dict:
        """Récupère les données d'un utilisateur"""
        if not self.db_ready:
            print(f"⚠️ get_user_data appelé mais db_ready = {self.db_ready}")
            return {
                'user_id': user_id, 'total_exp': 0, 'exp': 0, 'level': 0, 
                'total_messages': 0, 'voice_time': 0, 'bumps_count': 0, 
                'weekly_message_exp': 0, 'weekly_voice_exp': 0,
                'last_activity_time': None, 'inactivity_warning_sent': None,
                'inactivity_penalty_warning_sent': None
            }
        
        try:
            async with aiosqlite.connect(self.db_path) as db:
                cursor = await db.execute(
                    """SELECT user_id, total_exp, exp, level, total_messages, voice_time, bumps_count, 
                       weekly_message_exp, weekly_voice_exp, last_activity_time, inactivity_warning_sent, 
                       inactivity_penalty_warning_sent FROM user_levels WHERE user_id = ?""",
                    (user_id,)
                )
                result = await cursor.fetchone()
                
                if result:
                    return {
                        'user_id': result[0],
                        'total_exp': result[1] or 0,
                        'exp': result[2] or 0,
                        'level': result[3] or 0,
                        'total_messages': result[4] or 0,
                        'voice_time': result[5] or 0,
                        'bumps_count': result[6] or 0,
                        'weekly_message_exp': result[7] or 0,
                        'weekly_voice_exp': result[8] or 0,
                        'last_activity_time': result[9],
                        'inactivity_warning_sent': result[10],
                        'inactivity_penalty_warning_sent': result[11]
                    }
                else:
                    # Créer un nouvel utilisateur
                    current_time = datetime.now().isoformat()
                    await db.execute(
                        """INSERT INTO user_levels (user_id, total_exp, exp, level, bumps_count, 
                           weekly_message_exp, weekly_voice_exp, last_activity_time) 
                           VALUES (?, 0, 0, 0, 0, 0, 0, ?)""",
                        (user_id, current_time)
                    )
                    await db.commit()
                    return {
                        'user_id': user_id, 'total_exp': 0, 'exp': 0, 'level': 0, 
                        'total_messages': 0, 'voice_time': 0, 'bumps_count': 0, 
                        'weekly_message_exp': 0, 'weekly_voice_exp': 0,
                        'last_activity_time': current_time, 'inactivity_warning_sent': None,
                        'inactivity_penalty_warning_sent': None
                    }
        except Exception as e:
            print(f"❌ Erreur get_user_data: {e}")
            return {
                'user_id': user_id, 'total_exp': 0, 'exp': 0, 'level': 0, 
                'total_messages': 0, 'voice_time': 0, 'bumps_count': 0, 
                'weekly_message_exp': 0, 'weekly_voice_exp': 0,
                'last_activity_time': None, 'inactivity_warning_sent': None,
                'inactivity_penalty_warning_sent': None
            }

    def get_highest_deserved_role(self, level: int) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        """Retourne le rôle le plus élevé mérité pour un niveau donné"""
        highest_maintainable = None
        for req_level, role_id in self.config['maintainable_roles'].items():
            if level >= req_level and role_id != 0:
                if highest_maintainable is None or req_level > highest_maintainable[0]:
                    highest_maintainable = (req_level, role_id, 'maintainable')
        
        highest_permanent = None
        for req_level, role_id in self.config['level_rewards'].items():
            if level >= req_level and role_id != 0:
                if highest_permanent is None or req_level > highest_permanent[0]:
                    highest_permanent = (req_level, role_id, 'permanent')
        
        if highest_maintainable and highest_permanent:
            return highest_maintainable if highest_maintainable[0] > highest_permanent[0] else highest_permanent
        elif highest_maintainable:
            return highest_maintainable
        elif highest_permanent:
            return highest_permanent
        else:
            return None, None, None

    async def update_user_exp(self, user_id: int, exp_gain: int, from_voice: bool = False):
        """Met à jour l'EXP d'un utilisateur et gère les montées de niveau"""
        if not self.db_ready:
            print(f"⚠️ update_user_exp appelé mais db_ready = {self.db_ready}")
            return 0, 0, 0
        
        try:
            user_data = await self.get_user_data(user_id)
            old_level = user_data['level']
            new_total_exp = max(0, user_data['total_exp'] + exp_gain)
            new_exp = max(0, user_data['exp'] + exp_gain)
            new_level = self.calculate_level(new_total_exp)
            
            current_time = datetime.now().isoformat()
            
            async with aiosqlite.connect(self.db_path) as db:
                if from_voice:
                    await db.execute(
                        """UPDATE user_levels SET total_exp = ?, exp = ?, level = ?, 
                           voice_time = voice_time + 1, weekly_voice_exp = weekly_voice_exp + ?, 
                           last_voice_time = ?, last_activity_time = ?, updated_at = ? 
                           WHERE user_id = ?""",
                        (new_total_exp, new_exp, new_level, exp_gain, current_time, current_time, current_time, user_id)
                    )
                else:
                    await db.execute(
                        """UPDATE user_levels SET total_exp = ?, exp = ?, level = ?, 
                           total_messages = total_messages + 1, weekly_message_exp = weekly_message_exp + ?, 
                           last_message_time = ?, last_activity_time = ?, updated_at = ? 
                           WHERE user_id = ?""",
                        (new_total_exp, new_exp, new_level, exp_gain, current_time, current_time, current_time, user_id)
                    )
                await db.commit()
            
            if new_level != old_level:
                asyncio.create_task(self.sync_level_roles(user_id, old_level, new_level))
            
            return old_level, new_level, exp_gain
        except Exception as e:
            print(f"❌ Erreur update_user_exp: {e}")
            return 0, 0, 0

    async def sync_level_roles(self, user_id: int, old_level: int, new_level: int):
        """Synchronise les rôles de niveau avec le niveau actuel"""
        try:
            guild = self.bot.get_guild(int(os.getenv('GUILD_ID')))
            if not guild:
                return
            
            member = guild.get_member(user_id)
            if not member:
                return
            
            print(f"🔄 Synchronisation des rôles pour {member.display_name} ({old_level} → {new_level})")
            
            old_role_info = self.get_highest_deserved_role(old_level)
            new_role_info = self.get_highest_deserved_role(new_level)
            
            all_role_ids = list(self.config['level_rewards'].values()) + list(self.config['maintainable_roles'].values())
            removed_roles = []
            
            for role_id in all_role_ids:
                if role_id == 0:
                    continue
                role = guild.get_role(role_id)
                if role and role in member.roles:
                    await self.safe_remove_role(member, role, f"Synchronisation niveau {new_level}")
                    removed_roles.append(role.name)
                    print(f"🔄 Rôle {role.name} retiré de {member.display_name}")
            
            new_role_level, new_role_id, new_role_type = new_role_info
            if new_role_id and new_role_id != 0:
                new_role = guild.get_role(new_role_id)
                if new_role:
                    success = await self.safe_add_role(member, new_role, f"Niveau {new_level} atteint")
                    if success:
                        print(f"✅ Rôle {new_role.name} ({new_role_type}) ajouté à {member.display_name}")
                        
                        if new_role_type == 'maintainable' and old_level < new_role_level:
                            asyncio.create_task(self.notify_maintainable_role(member, new_role_level))
                        
                        if new_role_type == 'permanent' and new_role_level in self.config['reward_messages'] and old_level < new_role_level:
                            await self.announce_reward(member, new_role_level)
                        
                        await self.save_reward_to_db(user_id, new_role_level, new_role_id, new_role_type)
            else:
                await self.clear_user_rewards(user_id)
                    
        except Exception as e:
            print(f"❌ Erreur sync_level_roles: {e}")

    async def save_reward_to_db(self, user_id: int, level: int, role_id: int, role_type: str):
        """Enregistre une récompense dans la base de données"""
        try:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "DELETE FROM user_rewards WHERE user_id = ? AND reward_type IN ('level', 'maintainable')",
                    (user_id,)
                )
                await db.execute(
                    "INSERT INTO user_rewards (user_id, level_reached, role_id, reward_type) VALUES (?, ?, ?, ?)",
                    (user_id, level, role_id, role_type)
                )
                await db.commit()
        except Exception as e:
            print(f"❌ Erreur save_reward_to_db: {e}")

    async def clear_user_rewards(self, user_id: int):
        """Supprime les récompenses d'un utilisateur de la DB"""
        try:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "DELETE FROM user_rewards WHERE user_id = ? AND reward_type IN ('level', 'maintainable')",
                    (user_id,)
                )
                await db.commit()
        except Exception as e:
            print(f"❌ Erreur clear_user_rewards: {e}")

    async def notify_maintainable_role(self, member: discord.Member, level: int):
        """Envoie une notification DM pour un rôle maintenable obtenu"""
        try:
            message = self.config['maintainable_role_messages'].get(level)
            if not message:
                role_id = self.config['maintainable_roles'].get(level)
                role = member.guild.get_role(role_id) if role_id else None
                role_name = role.name if role else "Rôle Spécial"
                
                message = (
                    f"🏆 **Nouveau rôle maintenable !**\n\n"
                    f"Félicitations {member.display_name} !\n\n"
                    f"Tu as atteint le niveau {level} et obtenu le rôle **{role_name}** !\n\n"
                    f"⚠️ **Attention :** Ce rôle peut être perdu si tu restes inactif pendant 3 semaines. "
                    f"Continue à participer sur le serveur pour le conserver !"
                )
            
            await member.send(message)
            print(f"📧 Notification rôle maintenable envoyée à {member.display_name} pour le niveau {level}")
            
        except discord.Forbidden:
            print(f"❌ Impossible d'envoyer un DM à {member.display_name}")
        except Exception as e:
            print(f"❌ Erreur notify_maintainable_role: {e}")

    # Méthodes utilitaires
    def calculate_level(self, exp: int) -> int:
        """Calcule le niveau basé sur l'EXP"""
        if exp < 75:
            return 0
        return int(math.sqrt(exp / 75))

    def calculate_exp_for_level(self, level: int) -> int:
        """Calcule l'EXP requise pour un niveau"""
        return 75 * level * level

    def get_multiplier(self, member: discord.Member) -> float:
        """Calcule le multiplicateur d'EXP basé sur les rôles"""
        base_multiplier = 1.0
        bonus_multiplier = 0.0
        
        for role in member.roles:
            if role.id in self.config['role_multipliers']:
                bonus_multiplier += self.config['role_multipliers'][role.id]
        
        return base_multiplier + bonus_multiplier

    def is_admin(self, user: discord.Member) -> bool:
        """Vérifie si l'utilisateur est admin"""
        admin_role_id = os.getenv('ADMIN_ROLE_ID')
        if not admin_role_id or admin_role_id == 'your_admin_role_id':
            return False
        return any(role.id == int(admin_role_id) for role in user.roles)

    async def safe_add_role(self, member: discord.Member, role: discord.Role, reason: str = None):
        """Ajoute un rôle de manière sécurisée"""
        try:
            await self.rate_limiter.execute_request(
                member.add_roles(role, reason=reason),
                route=f'PATCH /guilds/{member.guild.id}/members/{member.id}',
                major_params={'guild_id': member.guild.id}
            )
            return True
        except Exception as e:
            print(f"❌ Erreur lors de l'attribution du rôle {role.name}: {e}")
            return False

    async def safe_remove_role(self, member: discord.Member, role: discord.Role, reason: str = None):
        """Retire un rôle de manière sécurisée"""
        try:
            await self.rate_limiter.execute_request(
                member.remove_roles(role, reason=reason),
                route=f'PATCH /guilds/{member.guild.id}/members/{member.id}',
                major_params={'guild_id': member.guild.id}
            )
            return True
        except Exception as e:
            print(f"❌ Erreur lors du retrait du rôle {role.name}: {e}")
            return False

    async def safe_send_message(self, channel: discord.TextChannel, content: str = None, embed: discord.Embed = None):
        """Envoie un message de manière sécurisée"""
        try:
            result = await self.rate_limiter.safe_send(channel, content, embed=embed)
            return result
        except Exception as e:
            print(f"❌ Erreur lors de l'envoi du message: {e}")
            return None

    async def safe_respond(self, interaction: discord.Interaction, content: str = None, embed: discord.Embed = None, ephemeral: bool = False):
        """Répond à une interaction de manière sécurisée"""
        try:
            return await self.rate_limiter.execute_request(
                interaction.response.send_message(content, embed=embed, ephemeral=ephemeral),
                route='POST /interactions/{interaction_id}/{interaction_token}/callback',
                major_params={'interaction_id': interaction.id}
            )
        except discord.InteractionResponded:
            try:
                return await self.rate_limiter.execute_request(
                    interaction.followup.send(content, embed=embed, ephemeral=ephemeral),
                    route='POST /webhooks/{application_id}/{interaction_token}',
                    major_params={'application_id': interaction.application_id}
                )
            except Exception as e:
                print(f"❌ Erreur lors du followup: {e}")
        except Exception as e:
            print(f"❌ Erreur lors de la réponse à l'interaction: {e}")

    async def safe_followup(self, interaction: discord.Interaction, content: str = None, embed: discord.Embed = None, ephemeral: bool = False):
        """Envoie un followup de manière sécurisée"""
        try:
            return await self.rate_limiter.execute_request(
                interaction.followup.send(content, embed=embed, ephemeral=ephemeral),
                route='POST /webhooks/{application_id}/{interaction_token}',
                major_params={'application_id': interaction.application_id}
            )
        except Exception as e:
            print(f"❌ Erreur lors du followup: {e}")

    async def announce_reward(self, member: discord.Member, level: int):
        """Annonce une récompense dans le channel niveaux"""
        try:
            niveaux_channel_id = os.getenv('NIVEAUX_CHANNEL_ID')
            
            if not niveaux_channel_id or niveaux_channel_id == 'niveaux_channel_id':
                print("❌ Channel ID des niveaux non configuré")
                return
            
            try:
                channel_id = int(niveaux_channel_id)
                channel = member.guild.get_channel(channel_id)
            except ValueError:
                print(f"❌ Channel ID invalide: {niveaux_channel_id}")
                return
            
            if not channel:
                print(f"❌ Channel {channel_id} introuvable")
                return
            
            message = self.config['reward_messages'].get(level)
            if message:
                message = message.format(user=member.mention)
            else:
                role_id = self.config['level_rewards'].get(level)
                role = member.guild.get_role(role_id) if role_id else None
                role_mention = role.mention if role else f"<@&{role_id}>"
                message = f"🎉 {member.mention} a atteint le niveau {level} et obtient le rôle {role_mention} !"
            
            await self.safe_send_message(channel, message)
                
        except Exception as e:
            print(f"❌ Erreur announce_reward: {e}")

    # Listeners
    @commands.Cog.listener()
    async def on_message(self, message):
        """Donne de l'EXP pour les messages"""
        if message.author.bot or not message.guild or message.guild.id != int(os.getenv('GUILD_ID')):
            return
        
        if not self.db_ready or message.channel.id in self.config['blacklisted_channels']:
            return
        
        user_id = message.author.id
        current_time = datetime.now()
        
        if user_id in self.message_cooldowns:
            time_diff = (current_time - self.message_cooldowns[user_id]).total_seconds()
            if time_diff < self.config['message_cooldown']:
                return
        
        base_exp = self.config['exp_per_message']
        multiplier = self.get_multiplier(message.author)
        final_exp = int(base_exp * multiplier)
        
        await self.update_user_exp(user_id, final_exp)
        
        self.message_cooldowns[user_id] = current_time

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Gère l'entrée/sortie des channels vocaux"""
        if member.bot or member.guild.id != int(os.getenv('GUILD_ID')):
            return
        
        current_time = datetime.now()
        
        if before.channel is None and after.channel is not None:
            if after.channel.id not in self.config['blacklisted_channels']:
                self.voice_times[member.id] = current_time
        
        elif before.channel is not None and after.channel is None:
            if member.id in self.voice_times:
                del self.voice_times[member.id]
        
        elif before.channel != after.channel:
            if after.channel and after.channel.id not in self.config['blacklisted_channels']:
                self.voice_times[member.id] = current_time
            elif member.id in self.voice_times:
                del self.voice_times[member.id]

    @tasks.loop(minutes=1)
    async def voice_exp_task(self):
        """Donne de l'EXP aux utilisateurs en vocal"""
        if not self.voice_times or not self.db_ready:
            return
        
        guild = self.bot.get_guild(int(os.getenv('GUILD_ID')))
        if not guild:
            return
        
        try:
            for user_id in list(self.voice_times.keys()):
                member = guild.get_member(user_id)
                if not member or not member.voice or not member.voice.channel:
                    if user_id in self.voice_times:
                        del self.voice_times[user_id]
                    continue
                
                voice_channel = member.voice.channel
                non_bot_members = [m for m in voice_channel.members if not m.bot]
                
                if len(non_bot_members) < 2:
                    continue
                
                base_exp = self.config['exp_per_voice_minute']
                multiplier = self.get_multiplier(member)
                final_exp = int(base_exp * multiplier)
                
                await self.update_user_exp(user_id, final_exp, from_voice=True)
        except Exception as e:
            print(f"❌ Erreur voice_exp_task: {e}")

    @tasks.loop(hours=24)
    async def weekly_reset_task(self):
        """Tâche de remise à zéro hebdomadaire"""
        pass

    @tasks.loop(hours=12)
    async def inactivity_check_task(self):
        """Tâche de vérification d'inactivité"""
        pass

    # Commandes slash
    @app_commands.command(name="niveau", description="Affiche le profil d'un utilisateur")
    @app_commands.describe(utilisateur="L'utilisateur dont afficher le profil")
    async def profile(self, interaction: discord.Interaction, utilisateur: Optional[discord.Member] = None):
        """Affiche le profil d'un utilisateur"""
        print(f"🔍 Commande /niveau appelée - db_ready: {self.db_ready}")
        
        if not self.db_ready:
            await interaction.response.send_message(
                f"❌ Système de niveau non disponible.\n"
                f"**Debug:** db_ready = {self.db_ready}\n"
                f"**Chemin DB:** `{self.db_path}`\n"
                f"**Fichier existe:** {os.path.exists(self.db_path)}\n"
                f"**Tâches démarrées:** {self.tasks_started}",
                ephemeral=True
            )
            return
        
        target_user = utilisateur or interaction.user
        user_data = await self.get_user_data(target_user.id)
        
        embed = discord.Embed(
            title=f"📊 Profil de {target_user.display_name}",
            color=discord.Color.blue()
        )
        
        embed.add_field(name="📈 Niveau", value=f"`{user_data['level']}`", inline=True)
        embed.add_field(name="⭐ EXP Total", value=f"`{user_data['total_exp']:,}`", inline=True)
        embed.add_field(name="💬 Messages", value=f"`{user_data['total_messages']:,}`", inline=True)
        embed.add_field(name="🎤 Temps Vocal", value=f"`{user_data['voice_time']:,}` min", inline=True)
        embed.add_field(name="🔄 Bumps", value=f"`{user_data['bumps_count']:,}`", inline=True)
        
        embed.add_field(name="📅 EXP Hebdo (Messages)", value=f"`{user_data['weekly_message_exp']:,}`", inline=True)
        embed.add_field(name="📅 EXP Hebdo (Vocal)", value=f"`{user_data['weekly_voice_exp']:,}`", inline=True)
        
        next_level = user_data['level'] + 1
        next_level_exp = self.calculate_exp_for_level(next_level)
        remaining_exp = next_level_exp - user_data['total_exp']
        
        if remaining_exp > 0:
            embed.add_field(name="🎯 Prochain Niveau", value=f"`{remaining_exp:,}` EXP", inline=True)
        
        role_level, role_id, role_type = self.get_highest_deserved_role(user_data['level'])
        if role_level is not None:
            role = target_user.guild.get_role(role_id)
            role_name = role.name if role else "Rôle Inconnu"
            role_emoji = "🏆" if role_type == "maintainable" else "⭐"
            embed.add_field(name=f"{role_emoji} Rôle Actuel", value=f"`{role_name}`", inline=True)
        
        embed.set_thumbnail(url=target_user.avatar.url if target_user.avatar else None)
        
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="level-debug", description="Debug de la base de données (Admin)")
    async def level_debug(self, interaction: discord.Interaction):
        """Commande de debug pour vérifier l'état de la base de données"""
        if not self.is_admin(interaction.user):
            await interaction.response.send_message("❌ Tu n'as pas la permission d'utiliser cette commande.", ephemeral=True)
            return
        
        if not self.db_ready:
            await interaction.response.send_message("❌ Base de données non prête.", ephemeral=True)
            return
        
        try:
            async with aiosqlite.connect(self.db_path) as db:
                # Compter les utilisateurs
                cursor = await db.execute("SELECT COUNT(*) FROM user_levels")
                total_users = (await cursor.fetchone())[0]
                
                # Top 10 utilisateurs
                cursor = await db.execute("SELECT user_id, total_exp, level FROM user_levels ORDER BY total_exp DESC LIMIT 10")
                top_users = await cursor.fetchall()
                
                # Vérifier les colonnes
                cursor = await db.execute("PRAGMA table_info(user_levels)")
                columns = await cursor.fetchall()
                
            embed = discord.Embed(title="🔧 Debug Base de Données", color=discord.Color.blue())
            embed.add_field(name="📊 Total Utilisateurs", value=f"`{total_users}`", inline=True)
            embed.add_field(name="📁 Chemin DB", value=f"`{self.db_path}`", inline=False)
            
            if top_users:
                top_desc = ""
                for i, (user_id, total_exp, level) in enumerate(top_users[:5], 1):
                    user = self.bot.get_user(user_id)
                    user_name = user.display_name if user else f"ID:{user_id}"
                    top_desc += f"`{i}.` {user_name} - Niv.{level} ({total_exp:,} EXP)\n"
                embed.add_field(name="🏆 Top 5 Utilisateurs", value=top_desc, inline=False)
            
            columns_desc = ", ".join([col[1] for col in columns])
            embed.add_field(name="📋 Colonnes", value=f"`{columns_desc}`", inline=False)
            
            await interaction.response.send_message(embed=embed, ephemeral=True)
            
        except Exception as e:
            await interaction.response.send_message(f"❌ Erreur: {str(e)}", ephemeral=True)

    @app_commands.command(name="set-total-exp", description="Définit l'EXP total d'un utilisateur (Admin)")
    @app_commands.describe(utilisateur="L'utilisateur dont modifier l'EXP total", montant="Nouveau montant d'EXP total")
    async def set_total_exp(self, interaction: discord.Interaction, utilisateur: discord.Member, montant: int):
        """Définit l'EXP total d'un utilisateur"""
        if not self.is_admin(interaction.user):
            await interaction.response.send_message("❌ Tu n'as pas la permission d'utiliser cette commande.", ephemeral=True)
            return
        
        if not self.db_ready:
            await interaction.response.send_message("❌ Base de données non prête.", ephemeral=True)
            return
        
        if montant < 0:
            await interaction.response.send_message("❌ Le montant ne peut pas être négatif.", ephemeral=True)
            return
        
        try:
            user_data = await self.get_user_data(utilisateur.id)
            old_level = user_data['level']
            new_level = self.calculate_level(montant)
            
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "UPDATE user_levels SET total_exp = ?, exp = ?, level = ?, updated_at = ? WHERE user_id = ?",
                    (montant, montant, new_level, datetime.now().isoformat(), utilisateur.id)
                )
                await db.commit()
            
            await self.sync_level_roles(utilisateur.id, old_level, new_level)
            
            embed = discord.Embed(
                title="✅ EXP Total Définie",
                description=f"EXP total de {utilisateur.mention} définie à **{montant:,}**",
                color=discord.Color.blue()
            )
            embed.add_field(name="📊 Niveau", value=f"{old_level} → {new_level}", inline=False)
            
            await interaction.response.send_message(embed=embed)
        except Exception as e:
            print(f"❌ Erreur set_total_exp: {e}")
            await interaction.response.send_message("❌ Erreur lors de la mise à jour.", ephemeral=True)

async def setup(bot):
    """Fonction setup avec suppression manuelle des commandes slash"""
    try:
        print("🔧 Début du setup du cog LevelingSystem...")
        
        # Supprimer le cog s'il existe déjà
        if 'LevelingSystem' in bot.cogs:
            print("🗑️ Suppression de l'ancien cog...")
            await bot.remove_cog('LevelingSystem')
            print("✅ Ancien cog LevelingSystem supprimé")
        
        # Supprimer manuellement les commandes slash de ce module
        commands_to_remove = ['niveau', 'level-debug', 'set-total-exp']
        
        for cmd_name in commands_to_remove:
            try:
                cmd = bot.tree.get_command(cmd_name)
                if cmd:
                    bot.tree.remove_command(cmd_name)
                    print(f"🗑️ Commande slash '{cmd_name}' supprimée")
            except Exception as e:
                print(f"⚠️ Erreur lors de la suppression de la commande '{cmd_name}': {e}")
        
        # Attendre un peu pour que les commandes soient nettoyées
        await asyncio.sleep(1)
        
        print("🔧 Ajout du nouveau cog...")
        # Ajouter le nouveau cog
        cog = LevelingSystem(bot)
        await bot.add_cog(cog)
        print("✅ Nouveau cog LevelingSystem ajouté")
        
        print(f"🎯 Setup terminé - db_ready: {cog.db_ready}")
        
    except Exception as e:
        print(f"❌ Erreur lors du chargement du cog LevelingSystem: {e}")
        import traceback
        print(traceback.format_exc())
        raise
