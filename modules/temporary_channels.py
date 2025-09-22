# modules/temporary_channels.py
import discord
from discord.ext import commands, tasks
import aiosqlite
import os
from dotenv import load_dotenv
import asyncio
import logging
import json
import re
from .rate_limiter import get_rate_limiter, safe_api_call

load_dotenv()

# Get the rate limiter instance
rate_limiter = get_rate_limiter()

class TemporaryChannels(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.creer_vocal_id = int(os.getenv('CREER_VOCAL_CHANNEL_ID', 0))
        self.vocal_category_id = int(os.getenv('VOCAL_CATEGORY_ID', 0))
        self.db_path = 'temporary_channels.db'
        self.control_messages = {}  # Store message references
        self.claim_views = {}  # Store claim ownership views by channel_id
        self.claim_messages = {}  # Store "canal sans propriétaire" messages by channel_id
        
    async def cog_load(self):
        await self.init_db()
        self.cleanup_task.start()
        self.rate_limit_cleanup.start()
        
    async def cog_unload(self):
        self.cleanup_task.cancel()
        self.rate_limit_cleanup.cancel()
        
    async def init_db(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute('''
                CREATE TABLE IF NOT EXISTS temp_channels (
                    channel_id INTEGER PRIMARY KEY,
                    owner_id INTEGER NOT NULL,
                    original_owner_id INTEGER,
                    portal_number INTEGER,
                    channel_type TEXT DEFAULT 'open',
                    soundboards_enabled BOOLEAN DEFAULT 1,
                    channel_name TEXT DEFAULT NULL,
                    member_limit INTEGER DEFAULT 0,
                    auto_apply_settings BOOLEAN DEFAULT 0
                )
            ''')
            
            # Add columns if they don't exist
            columns_to_add = [
                ('original_owner_id', 'INTEGER'),
                ('portal_number', 'INTEGER'),
                ('channel_name', 'TEXT DEFAULT NULL'),
                ('member_limit', 'INTEGER DEFAULT 0'),
                ('auto_apply_settings', 'BOOLEAN DEFAULT 0')
            ]
            
            for column_name, column_type in columns_to_add:
                try:
                    await db.execute(f'ALTER TABLE temp_channels ADD COLUMN {column_name} {column_type}')
                    await db.commit()
                except aiosqlite.OperationalError:
                    pass
            
            await db.execute('''
                CREATE TABLE IF NOT EXISTS channel_whitelist (
                    channel_id INTEGER,
                    user_id INTEGER,
                    PRIMARY KEY (channel_id, user_id),
                    FOREIGN KEY (channel_id) REFERENCES temp_channels (channel_id) ON DELETE CASCADE
                )
            ''')
            
            await db.execute('''
                CREATE TABLE IF NOT EXISTS channel_blacklist (
                    channel_id INTEGER,
                    user_id INTEGER,
                    PRIMARY KEY (channel_id, user_id),
                    FOREIGN KEY (channel_id) REFERENCES temp_channels (channel_id) ON DELETE CASCADE
                )
            ''')
            
            await db.execute('''
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id INTEGER PRIMARY KEY,
                    channel_type TEXT DEFAULT 'open',
                    soundboards_enabled BOOLEAN DEFAULT 1,
                    whitelist_json TEXT DEFAULT '[]',
                    blacklist_json TEXT DEFAULT '[]',
                    default_channel_name TEXT DEFAULT NULL,
                    default_member_limit INTEGER DEFAULT 0,
                    auto_apply_enabled BOOLEAN DEFAULT 0
                )
            ''')
            
            # Add new columns to user_settings if they don't exist
            user_columns_to_add = [
                ('default_channel_name', 'TEXT DEFAULT NULL'),
                ('default_member_limit', 'INTEGER DEFAULT 0'),
                ('auto_apply_enabled', 'BOOLEAN DEFAULT 0')
            ]
            
            for column_name, column_type in user_columns_to_add:
                try:
                    await db.execute(f'ALTER TABLE user_settings ADD COLUMN {column_name} {column_type}')
                    await db.commit()
                except aiosqlite.OperationalError:
                    pass
            
            await db.commit()
    
    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        # Handle creation channel joins
        if after.channel and after.channel.id == self.creer_vocal_id:
            await self.create_temp_channel(member)
        
        # Handle joining temp channels (only when actually joining, not state changes)
        if (after.channel and before.channel != after.channel and 
            await self.is_temp_channel(after.channel.id)):
            await self.handle_join_temp_channel(after.channel, member)
        
        # Handle leaving temp channels (only when actually leaving, not mute/unmute)
        if (before.channel and before.channel != after.channel and 
            await self.is_temp_channel(before.channel.id)):
            await self.handle_leave_temp_channel(before.channel, member)
    
    async def handle_join_temp_channel(self, channel, member):
        """Handle when someone joins a temp channel - check for automatic ownership restoration"""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                'SELECT owner_id, original_owner_id FROM temp_channels WHERE channel_id = ?',
                (channel.id,)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return
                current_owner_id, original_owner_id = row
        
        # Check if original owner is rejoining and current owner is not in channel
        if (original_owner_id and member.id == original_owner_id and 
            current_owner_id != original_owner_id):
            
            current_owner = channel.guild.get_member(current_owner_id)
            if not current_owner or current_owner not in channel.members:
                # Restore ownership to original owner
                await self.transfer_ownership_to(channel, member.id, automatic=True)
                
                # Update any existing claim ownership view and remove claim message
                await self.cleanup_claim_system(channel.id, member)
                
                embed = discord.Embed(
                    title="👑 Propriété Automatiquement Restaurée",
                    description=f"**{member.display_name}** a retrouvé la propriété de son canal !",
                    color=0x00ff00
                )
                try:
                    await rate_limiter.safe_send(channel, embed=embed)
                except discord.Forbidden:
                    pass
    
    async def cleanup_claim_system(self, channel_id, returning_owner=None):
        """Clean up claim ownership system when ownership changes"""
        # Update and remove claim view
        if channel_id in self.claim_views:
            view = self.claim_views[channel_id]
            if returning_owner:
                await view.update_for_owner_return(returning_owner)
            del self.claim_views[channel_id]
        
        # Delete claim message
        if channel_id in self.claim_messages:
            try:
                await rate_limiter.safe_delete(self.claim_messages[channel_id])
            except (discord.NotFound, discord.HTTPException):
                pass
            del self.claim_messages[channel_id]
    
    async def transfer_ownership_to(self, channel, new_owner_id, automatic=False):
        """Transfer ownership of a channel to a new owner"""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                'UPDATE temp_channels SET owner_id = ? WHERE channel_id = ?',
                (new_owner_id, channel.id)
            )
            await db.commit()
        
        guild = channel.guild
        new_owner = guild.get_member(new_owner_id)
        if not new_owner:
            return False
        
        # Remove all existing management permissions except for new owner
        for member, overwrite in channel.overwrites.items():
            if isinstance(member, discord.Member) and member != new_owner:
                if overwrite.manage_channels:
                    await rate_limiter.safe_channel_edit(channel, overwrites={
                        **channel.overwrites,
                        member: discord.PermissionOverwrite.from_pair(
                            discord.Permissions.none(), 
                            discord.Permissions.none()
                        )
                    })
        
        # Give new owner permissions (manage_channels but NOT manage_permissions)
        owner_overwrites = discord.PermissionOverwrite(
            manage_channels=True,
            connect=True,
            view_channel=True,
            use_soundboard=True,
            move_members=True,
            mute_members=True,
            deafen_members=True
        )
        
        await rate_limiter.safe_channel_edit(channel, overwrites={
            **channel.overwrites,
            new_owner: owner_overwrites
        })
        
        # Send new control embed
        if not automatic:
            await self.send_control_embed(channel, new_owner_id)
        
        return True
    
    async def get_next_portal_number(self):
        """Get the next available portal number from database"""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                'SELECT portal_number FROM temp_channels WHERE portal_number IS NOT NULL ORDER BY portal_number'
            ) as cursor:
                used_numbers = [row[0] for row in await cursor.fetchall()]
        
        # Find the first available number
        if not used_numbers:
            return 1
        
        # Sort and find the first gap, or return max + 1
        used_numbers.sort()
        for i, num in enumerate(used_numbers, 1):
            if i != num:
                return i
        
        return max(used_numbers) + 1
    
    async def create_temp_channel(self, member):
        guild = member.guild
        category = discord.utils.get(guild.categories, id=self.vocal_category_id) if self.vocal_category_id else None
        
        if not category:
            creer_channel = guild.get_channel(self.creer_vocal_id)
            if creer_channel:
                category = creer_channel.category
        
        if not category:
            logging.error("No valid category found for temporary channels")
            return
        
        # Get next available portal number
        portal_number = await self.get_next_portal_number()
        channel_name = f"🌀 Portail #{portal_number}"
        
        # Check if user has auto-apply settings enabled
        auto_apply_settings = False
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                'SELECT auto_apply_enabled, channel_type, soundboards_enabled, default_channel_name, default_member_limit, whitelist_json, blacklist_json FROM user_settings WHERE user_id = ?',
                (member.id,)
            ) as cursor:
                settings_row = await cursor.fetchone()
                if settings_row:
                    auto_apply_enabled, saved_type, saved_soundboards, saved_name, saved_limit, saved_whitelist, saved_blacklist = settings_row
                    if auto_apply_enabled:
                        auto_apply_settings = True
                        if saved_name:
                            channel_name = saved_name
        
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(connect=True, view_channel=True),
            member: discord.PermissionOverwrite(
                manage_channels=True,
                connect=True,
                view_channel=True,
                use_soundboard=True,
                move_members=True,
                mute_members=True,
                deafen_members=True
            )
        }
        
        # Create voice channel with rate limiting
        channel = await rate_limiter.execute_request(
            category.create_voice_channel(
                name=channel_name,
                overwrites=overwrites,
                user_limit=saved_limit if auto_apply_settings and saved_limit > 0 else None
            ),
            route=f'POST /guilds/{guild.id}/channels',
            major_params={'guild_id': guild.id}
        )
        
        if not channel:
            logging.error("Failed to create temporary voice channel")
            return
        
        # Insert into database with auto-apply settings if enabled
        if auto_apply_settings:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    'INSERT INTO temp_channels (channel_id, owner_id, original_owner_id, portal_number, channel_name, channel_type, soundboards_enabled, member_limit, auto_apply_settings) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (channel.id, member.id, member.id, portal_number, channel_name, saved_type, saved_soundboards, saved_limit or 0, 1)
                )
                
                # Apply whitelist/blacklist
                whitelist = json.loads(saved_whitelist)
                blacklist = json.loads(saved_blacklist)
                
                for user_id in whitelist:
                    await db.execute(
                        'INSERT INTO channel_whitelist (channel_id, user_id) VALUES (?, ?)',
                        (channel.id, int(user_id))
                    )
                
                for user_id in blacklist:
                    await db.execute(
                        'INSERT INTO channel_blacklist (channel_id, user_id) VALUES (?, ?)',
                        (channel.id, int(user_id))
                    )
                
                await db.commit()
        else:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    'INSERT INTO temp_channels (channel_id, owner_id, original_owner_id, portal_number, channel_name) VALUES (?, ?, ?, ?, ?)',
                    (channel.id, member.id, member.id, portal_number, channel_name)
                )
                await db.commit()
        
        # Move member with rate limiting
        await rate_limiter.execute_request(
            member.move_to(channel),
            route=f'PATCH /guilds/{guild.id}/members/{member.id}',
            major_params={'guild_id': guild.id}
        )
        
        # Apply auto settings if enabled
        if auto_apply_settings:
            # Apply channel type and permissions
            await self.apply_channel_settings_from_db(channel.id)
        
        # Wait a moment for the channel to be fully created
        await asyncio.sleep(1)
        await self.send_control_embed(channel, member.id)
    
    async def apply_channel_settings_from_db(self, channel_id):
        """Apply channel settings from database"""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                'SELECT channel_type, soundboards_enabled FROM temp_channels WHERE channel_id = ?',
                (channel_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return
                channel_type, soundboards_enabled = row
        
        channel = self.bot.get_channel(channel_id)
        if not channel:
            return
        
        # Apply channel type permissions
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                'SELECT owner_id FROM temp_channels WHERE channel_id = ?',
                (channel_id,)
            ) as cursor:
                owner_row = await cursor.fetchone()
                if not owner_row:
                    return
                owner_id = owner_row[0]
            
            async with db.execute(
                'SELECT user_id FROM channel_whitelist WHERE channel_id = ?',
                (channel_id,)
            ) as cursor:
                whitelist_ids = [row[0] for row in await cursor.fetchall()]
            
            async with db.execute(
                'SELECT user_id FROM channel_blacklist WHERE channel_id = ?',
                (channel_id,)
            ) as cursor:
                blacklist_ids = [row[0] for row in await cursor.fetchall()]
        
        guild = channel.guild
        owner = guild.get_member(owner_id)
        
        overwrites = {
            owner: discord.PermissionOverwrite(
                manage_channels=True,
                connect=True,
                view_channel=True,
                use_soundboard=True,
                move_members=True,
                mute_members=True,
                deafen_members=True
            )
        }
        
        if channel_type == 'open':
            overwrites[guild.default_role] = discord.PermissionOverwrite(
                connect=True,
                view_channel=True
            )
        elif channel_type == 'fermé':
            overwrites[guild.default_role] = discord.PermissionOverwrite(
                connect=False,
                view_channel=True
            )
        elif channel_type == 'privé':
            overwrites[guild.default_role] = discord.PermissionOverwrite(
                connect=False,
                view_channel=False
            )
        
        for user_id in whitelist_ids:
            member_obj = guild.get_member(user_id)
            if member_obj:
                overwrites[member_obj] = discord.PermissionOverwrite(
                    connect=True,
                    view_channel=True
                )
        
        for user_id in blacklist_ids:
            member_obj = guild.get_member(user_id)
            if member_obj:
                overwrites[member_obj] = discord.PermissionOverwrite(
                    connect=False,
                    view_channel=False
                )
        
        await rate_limiter.safe_channel_edit(channel, overwrites=overwrites)
        
        # Apply soundboard permissions
        for member_obj in channel.members:
            if member_obj.id == owner_id:
                continue
            member_overwrites = channel.overwrites_for(member_obj)
            if soundboards_enabled:
                member_overwrites.use_soundboard = None
            else:
                member_overwrites.use_soundboard = False
            await rate_limiter.execute_request(
                channel.set_permissions(member_obj, overwrite=member_overwrites),
                route=f'PUT /channels/{channel.id}/permissions/{member_obj.id}',
                major_params={'channel_id': channel.id}
            )
    
    async def send_control_embed(self, channel, owner_id):
        owner = self.bot.get_user(owner_id)
        
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                'SELECT channel_type, soundboards_enabled, channel_name, member_limit, auto_apply_settings FROM temp_channels WHERE channel_id = ?',
                (channel.id,)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return
                channel_type, soundboards, channel_name, member_limit, auto_apply_settings = row
            
            async with db.execute(
                'SELECT user_id FROM channel_whitelist WHERE channel_id = ?',
                (channel.id,)
            ) as cursor:
                whitelist_ids = [row[0] for row in await cursor.fetchall()]
            
            async with db.execute(
                'SELECT user_id FROM channel_blacklist WHERE channel_id = ?',
                (channel.id,)
            ) as cursor:
                blacklist_ids = [row[0] for row in await cursor.fetchall()]
        
        embed = discord.Embed(
            title="⚙️ Configuration du Canal Temporaire",
            description=f"Bienvenue **{owner.display_name if owner else 'Inconnu'}** ! Vous êtes maintenant propriétaire de ce canal vocal.\nUtilisez les boutons ci-dessous pour personnaliser votre expérience.",
            color=0x5865F2
        )
        
        # Current state display
        state_emojis = {
            'open': '🟢',
            'fermé': '🔒', 
            'privé': '🔴'
        }
        
        # Channel info display
        current_name = channel_name if channel_name else channel.name
        current_limit = f"{member_limit} membres" if member_limit > 0 else "Illimité"
        
        embed.add_field(
            name="📊 Configuration Actuelle",
            value=f"{state_emojis[channel_type]} **Mode: {channel_type.title()}**\n🎵 Soundboards: {'✅ Activés' if soundboards else '❌ Désactivés'}\n🏷️ Nom: **{current_name}**\n👥 Limite: **{current_limit}**\n🔄 Auto-appliquer: {'✅ Activé' if auto_apply_settings else '❌ Désactivé'}",
            inline=True
        )
        
        embed.add_field(
            name="👥 Membres Gérés",
            value=f"📝 Liste Blanche: **{len(whitelist_ids)}** membres\n🚫 Liste Noire: **{len(blacklist_ids)}** membres",
            inline=True
        )
        
        embed.add_field(
            name="",
            value="",
            inline=False
        )
        
        # Explanations
        embed.add_field(
            name="🌍 Mode Ouvert",
            value="Tout le monde peut voir et rejoindre le canal sans restriction.",
            inline=True
        )
        
        embed.add_field(
            name="🔒 Mode Fermé", 
            value="Le canal reste visible mais seuls les membres de la liste blanche peuvent le rejoindre.",
            inline=True
        )
        
        embed.add_field(
            name="🔴 Mode Privé",
            value="Le canal devient invisible et inaccessible au public. Seule la liste blanche peut le voir et s'y connecter.",
            inline=True
        )
        
        if whitelist_ids or blacklist_ids:
            lists_value = ""
            if whitelist_ids:
                whitelist_names = []
                for user_id in whitelist_ids[:5]:
                    user = self.bot.get_user(user_id)
                    whitelist_names.append(f"• {user.display_name if user else f'ID: {user_id}'}")
                lists_value += f"📝 **Liste Blanche:**\n" + "\n".join(whitelist_names)
                if len(whitelist_ids) > 5:
                    lists_value += f"\n*... et {len(whitelist_ids) - 5} autres*"
                lists_value += "\n\n"
            
            if blacklist_ids:
                blacklist_names = []
                for user_id in blacklist_ids[:5]:
                    user = self.bot.get_user(user_id)
                    blacklist_names.append(f"• {user.display_name if user else f'ID: {user_id}'}")
                lists_value += f"🚫 **Liste Noire:**\n" + "\n".join(blacklist_names)
                if len(blacklist_ids) > 5:
                    lists_value += f"\n*... et {len(blacklist_ids) - 5} autres*"
            
            embed.add_field(
                name="👤 Membres dans les Listes",
                value=lists_value,
                inline=False
            )
        
        embed.add_field(
            name="💾 Paramètres Sauvegardés",
            value="• **Sauvegarder** : Enregistre la configuration actuelle\n• **Utiliser paramètres** : Applique votre configuration sauvegardée\n• **Auto-appliquer** : Active l'application automatique pour vos prochains canaux\n• **Transférer** : Donne la propriété à un autre membre",
            inline=False
        )
        
        embed.set_footer(text="💡 Astuce: Activez l'auto-application pour que vos paramètres soient appliqués automatiquement !")
        
        view = ChannelControlView(self, channel.id, owner_id, channel_type, soundboards, channel_name, member_limit, auto_apply_settings)
        
        try:
            # Check if we already have a control message for this channel
            if channel.id in self.control_messages:
                try:
                    await rate_limiter.safe_edit(self.control_messages[channel.id], embed=embed, view=view)
                    return
                except (discord.NotFound, discord.HTTPException):
                    # Message was deleted, remove from cache
                    del self.control_messages[channel.id]
            
            # Send new message
            message = await rate_limiter.safe_send(channel, embed=embed, view=view)
            if message:
                self.control_messages[channel.id] = message
            
        except discord.Forbidden:
            # Fallback to COMMANDES_ADMIN if can't send to voice channel
            admin_channel_id = int(os.getenv('COMMANDES_ADMIN_CHANNEL_ID', 0))
            if admin_channel_id:
                admin_channel = channel.guild.get_channel(admin_channel_id)
                if admin_channel:
                    embed.add_field(name="🎯 Canal Concerné", value=f"{channel.name} ({channel.id})", inline=False)
                    message = await rate_limiter.safe_send(admin_channel, embed=embed, view=view)
                    if message:
                        self.control_messages[channel.id] = message
            logging.error(f"Cannot send message to voice channel {channel.id}")
        except Exception as e:
            logging.error(f"Error sending control embed: {e}")
    
    async def is_temp_channel(self, channel_id):
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                'SELECT 1 FROM temp_channels WHERE channel_id = ?',
                (channel_id,)
            ) as cursor:
                return await cursor.fetchone() is not None
    
    async def handle_leave_temp_channel(self, channel, member):
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                'SELECT owner_id FROM temp_channels WHERE channel_id = ?',
                (channel.id,)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return
                owner_id = row[0]
        
        # Only send claim ownership if owner left and there are still people in channel
        if member.id == owner_id and len(channel.members) > 0:
            # Check if we already have a claim message for this channel
            if channel.id in self.claim_messages:
                # Already have a claim message, don't send another
                return
                
            embed = discord.Embed(
                title="👑 Canal Sans Propriétaire",
                description=f"Le propriétaire du canal a quitté.\nSi vous êtes dans ce canal, vous pouvez en devenir le nouveau propriétaire !",
                color=0xf39c12
            )
            embed.add_field(
                name="ℹ️ Comment procéder ?",
                value="• Assurez-vous d'être connecté au canal vocal\n• Cliquez sur le bouton ci-dessous\n• Vous obtiendrez tous les droits de gestion",
                inline=False
            )
            view = ClaimOwnershipView(self, channel.id)
            self.claim_views[channel.id] = view  # Store the view reference
            
            try:
                message = await rate_limiter.safe_send(channel, embed=embed, view=view)
                if message:
                    view.message = message  # Store message reference in view
                    self.claim_messages[channel.id] = message  # Store for cleanup
            except discord.Forbidden:
                admin_channel_id = int(os.getenv('COMMANDES_ADMIN_CHANNEL_ID', 0))
                if admin_channel_id:
                    admin_channel = channel.guild.get_channel(admin_channel_id)
                    if admin_channel:
                        embed.add_field(name="🎯 Canal", value=f"{channel.name} ({channel.id})", inline=False)
                        message = await rate_limiter.safe_send(admin_channel, embed=embed, view=view)
                        if message:
                            view.message = message
                            self.claim_messages[channel.id] = message
        elif len(channel.members) == 0:
            await self.delete_temp_channel(channel.id)
    
    async def delete_temp_channel(self, channel_id):
        # Remove from control messages cache
        if channel_id in self.control_messages:
            del self.control_messages[channel_id]
        
        # Remove from claim views cache
        if channel_id in self.claim_views:
            del self.claim_views[channel_id]
        
        # Remove from claim messages cache
        if channel_id in self.claim_messages:
            del self.claim_messages[channel_id]
            
        channel = self.bot.get_channel(channel_id)
        if channel:
            try:
                await rate_limiter.safe_channel_delete(channel)
            except (discord.NotFound, discord.Forbidden):
                pass
        
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute('DELETE FROM temp_channels WHERE channel_id = ?', (channel_id,))
            await db.commit()
    
    @tasks.loop(minutes=5)
    async def cleanup_task(self):
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute('SELECT channel_id FROM temp_channels') as cursor:
                channel_ids = [row[0] for row in await cursor.fetchall()]
        
        for channel_id in channel_ids:
            channel = self.bot.get_channel(channel_id)
            if not channel or len(channel.members) == 0:
                await self.delete_temp_channel(channel_id)

    @tasks.loop(minutes=30)
    async def rate_limit_cleanup(self):
        """Clean up expired rate limit buckets"""
        await rate_limiter.cleanup_expired_buckets()

    @cleanup_task.before_loop
    async def before_cleanup_task(self):
        await self.bot.wait_until_ready()

    @rate_limit_cleanup.before_loop
    async def before_rate_limit_cleanup(self):
        await self.bot.wait_until_ready()

class ChannelControlView(discord.ui.View):
    def __init__(self, cog, channel_id, owner_id, current_type, soundboards_enabled, channel_name, member_limit, auto_apply_settings):
        super().__init__(timeout=None)
        self.cog = cog
        self.channel_id = channel_id
        self.owner_id = owner_id
        self.current_type = current_type
        self.soundboards_enabled = soundboards_enabled
        self.channel_name = channel_name
        self.member_limit = member_limit
        self.auto_apply_settings = auto_apply_settings
        
        # Update button styles based on current state
        self.update_button_styles()
    
    def update_button_styles(self):
        # Clear existing items and re-add with correct styles
        self.clear_items()
        
        # Channel type buttons
        self.add_item(discord.ui.Button(
            label="🌍 Ouvert",
            style=discord.ButtonStyle.green if self.current_type == 'open' else discord.ButtonStyle.secondary,
            custom_id="open",
            row=0
        ))
        
        self.add_item(discord.ui.Button(
            label="🔒 Fermé",
            style=discord.ButtonStyle.green if self.current_type == 'fermé' else discord.ButtonStyle.secondary,
            custom_id="fermé",
            row=0
        ))
        
        self.add_item(discord.ui.Button(
            label="🔴 Privé",
            style=discord.ButtonStyle.green if self.current_type == 'privé' else discord.ButtonStyle.secondary,
            custom_id="privé",
            row=0
        ))
        
        # Channel customization buttons
        self.add_item(discord.ui.Button(
            label="🏷️ Nom Canal",
            style=discord.ButtonStyle.primary,
            custom_id="channel_name",
            row=1
        ))
        
        self.add_item(discord.ui.Button(
            label="👥 Limite Membres",
            style=discord.ButtonStyle.primary,
            custom_id="member_limit",
            row=1
        ))
        
        # Management buttons
        self.add_item(discord.ui.Button(
            label="📝 Liste Blanche",
            style=discord.ButtonStyle.primary,
            custom_id="whitelist",
            row=2
        ))
        
        self.add_item(discord.ui.Button(
            label="🚫 Liste Noire",
            style=discord.ButtonStyle.danger,
            custom_id="blacklist",
            row=2
        ))
        
        self.add_item(discord.ui.Button(
            label="🗑️ Retirer des listes",
            style=discord.ButtonStyle.secondary,
            custom_id="remove_from_lists",
            row=2
        ))
        
        # Settings buttons
        self.add_item(discord.ui.Button(
            label="🎵 Soundboards",
            style=discord.ButtonStyle.green if self.soundboards_enabled else discord.ButtonStyle.secondary,
            custom_id="soundboards",
            row=3
        ))
        
        self.add_item(discord.ui.Button(
            label="👑 Transférer",
            style=discord.ButtonStyle.danger,
            custom_id="transfer",
            row=3
        ))
        
        # Save/Load buttons
        self.add_item(discord.ui.Button(
            label="💾 Sauvegarder",
            style=discord.ButtonStyle.secondary,
            custom_id="save",
            row=4
        ))
        
        self.add_item(discord.ui.Button(
            label="📋 Utiliser paramètres",
            style=discord.ButtonStyle.secondary,
            custom_id="load",
            row=4
        ))
        
        self.add_item(discord.ui.Button(
            label="🔄 Auto-appliquer",
            style=discord.ButtonStyle.green if self.auto_apply_settings else discord.ButtonStyle.danger,
            custom_id="auto_apply",
            row=4
        ))
        
        # Set callbacks for all buttons
        for item in self.children:
            if item.custom_id == "open":
                item.callback = self.open_channel
            elif item.custom_id == "fermé":
                item.callback = self.close_channel
            elif item.custom_id == "privé":
                item.callback = self.private_channel
            elif item.custom_id == "channel_name":
                item.callback = self.set_channel_name
            elif item.custom_id == "member_limit":
                item.callback = self.set_member_limit
            elif item.custom_id == "whitelist":
                item.callback = self.whitelist
            elif item.custom_id == "blacklist":
                item.callback = self.blacklist
            elif item.custom_id == "remove_from_lists":
                item.callback = self.remove_from_lists
            elif item.custom_id == "transfer":
                item.callback = self.transfer_ownership
            elif item.custom_id == "soundboards":
                item.callback = self.toggle_soundboards
            elif item.custom_id == "save":
                item.callback = self.save_settings
            elif item.custom_id == "load":
                item.callback = self.load_settings
            elif item.custom_id == "auto_apply":
                item.callback = self.toggle_auto_apply
    
    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ Vous n'êtes pas le propriétaire de ce canal.", ephemeral=True)
            return False
        return True
    
    async def open_channel(self, interaction):
        await self.set_channel_type(interaction, 'open')
    
    async def close_channel(self, interaction):
        await self.set_channel_type(interaction, 'fermé')
    
    async def private_channel(self, interaction):
        await self.set_channel_type(interaction, 'privé')
    
    async def set_channel_name(self, interaction):
        await interaction.response.send_message(
            "🏷️ **Définir le Nom du Canal**\n\nÉcrivez le nouveau nom pour votre canal (32 caractères max):\n\n*Exemple: 🎮 Salle de jeu*\n\n💡 Laissez vide pour utiliser le nom par défaut (Portail #X).",
            ephemeral=True
        )
        
        def check(m):
            return m.author.id == interaction.user.id and m.channel == interaction.channel
        
        try:
            message = await self.cog.bot.wait_for('message', check=check, timeout=60.0)
            new_name = message.content.strip() if message.content.strip() else None
            
            if new_name and len(new_name) > 32:
                await interaction.followup.send("❌ Le nom ne peut pas dépasser 32 caractères.", ephemeral=True)
                try:
                    await rate_limiter.safe_delete(message)
                except discord.NotFound:
                    pass
                return
            
            # Get default name if no custom name provided
            if not new_name:
                async with aiosqlite.connect(self.cog.db_path) as db:
                    async with db.execute(
                        'SELECT portal_number FROM temp_channels WHERE channel_id = ?',
                        (self.channel_id,)
                    ) as cursor:
                        row = await cursor.fetchone()
                        if row:
                            new_name = f"🌀 Portail #{row[0]}"
            
            # Update name in database
            async with aiosqlite.connect(self.cog.db_path) as db:
                await db.execute(
                    'UPDATE temp_channels SET channel_name = ? WHERE channel_id = ?',
                    (new_name, self.channel_id)
                )
                await db.commit()
            
            # Apply name to channel
            channel = self.cog.bot.get_channel(self.channel_id)
            if channel and new_name:
                try:
                    await rate_limiter.safe_channel_edit(channel, name=new_name)
                except discord.HTTPException:
                    await interaction.followup.send("⚠️ Impossible de changer le nom du canal.", ephemeral=True)
            
            self.channel_name = new_name
            await interaction.followup.send(f"✅ Nom du canal défini : **{new_name}**", ephemeral=True)
            await self.refresh_embed()
            
            try:
                await rate_limiter.safe_delete(message)
            except discord.NotFound:
                pass
                
        except asyncio.TimeoutError:
            await interaction.followup.send("⏰ Temps écoulé.", ephemeral=True)
    
    async def set_member_limit(self, interaction):
        await interaction.response.send_message(
            "👥 **Définir la Limite de Membres**\n\nÉcrivez le nombre maximum de membres (0-99):\n\n*Exemple: 5*\n\n💡 Utilisez 0 pour une limite illimitée.",
            ephemeral=True
        )
        
        def check(m):
            return m.author.id == interaction.user.id and m.channel == interaction.channel
        
        try:
            message = await self.cog.bot.wait_for('message', check=check, timeout=60.0)
            
            try:
                new_limit = int(message.content.strip())
                if new_limit < 0 or new_limit > 99:
                    await interaction.followup.send("❌ La limite doit être entre 0 et 99.", ephemeral=True)
                    try:
                        await rate_limiter.safe_delete(message)
                    except discord.NotFound:
                        pass
                    return
            except ValueError:
                await interaction.followup.send("❌ Veuillez entrer un nombre valide.", ephemeral=True)
                try:
                    await rate_limiter.safe_delete(message)
                except discord.NotFound:
                    pass
                return
            
            # Update limit in database
            async with aiosqlite.connect(self.cog.db_path) as db:
                await db.execute(
                    'UPDATE temp_channels SET member_limit = ? WHERE channel_id = ?',
                    (new_limit, self.channel_id)
                )
                await db.commit()
            
            # Apply limit to channel
            channel = self.cog.bot.get_channel(self.channel_id)
            if channel:
                try:
                    await rate_limiter.safe_channel_edit(channel, user_limit=new_limit if new_limit > 0 else None)
                except discord.HTTPException:
                    await interaction.followup.send("⚠️ Impossible de définir la limite de membres.", ephemeral=True)
            
            self.member_limit = new_limit
            limit_text = f"{new_limit} membres" if new_limit > 0 else "Illimitée"
            await interaction.followup.send(f"✅ Limite de membres définie : **{limit_text}**", ephemeral=True)
            await self.refresh_embed()
            
            try:
                await rate_limiter.safe_delete(message)
            except discord.NotFound:
                pass
                
        except asyncio.TimeoutError:
            await interaction.followup.send("⏰ Temps écoulé.", ephemeral=True)
    
    async def whitelist(self, interaction):
        await interaction.response.send_message(
            "📝 **Liste Blanche**\n\nMentionnez les utilisateurs ou donnez leurs IDs (séparés par des espaces) à ajouter à la liste blanche:\n\n*Exemple: @User1 @User2 123456789*",
            ephemeral=True
        )
        
        def check(m):
            return m.author.id == interaction.user.id and m.channel == interaction.channel
        
        try:
            message = await self.cog.bot.wait_for('message', check=check, timeout=60.0)
            await self.process_user_list(interaction, message.content, 'whitelist')
            try:
                await rate_limiter.safe_delete(message)
            except discord.NotFound:
                pass
        except asyncio.TimeoutError:
            await interaction.followup.send("⏰ Temps écoulé.", ephemeral=True)
    
    async def blacklist(self, interaction):
        await interaction.response.send_message(
            "🚫 **Liste Noire**\n\nMentionnez les utilisateurs ou donnez leurs IDs (séparés par des espaces) à ajouter à la liste noire:\n\n*Exemple: @User1 @User2 123456789*",
            ephemeral=True
        )
        
        def check(m):
            return m.author.id == interaction.user.id and m.channel == interaction.channel
        
        try:
            message = await self.cog.bot.wait_for('message', check=check, timeout=60.0)
            await self.process_user_list(interaction, message.content, 'blacklist')
            try:
                await rate_limiter.safe_delete(message)
            except discord.NotFound:
                pass
        except asyncio.TimeoutError:
            await interaction.followup.send("⏰ Temps écoulé.", ephemeral=True)
    
    async def remove_from_lists(self, interaction):
        await interaction.response.send_message(
            "🗑️ **Retirer des Listes**\n\nMentionnez les utilisateurs ou donnez leurs IDs (séparés par des espaces) à retirer des listes blanche et noire:\n\n*Exemple: @User1 @User2 123456789*",
            ephemeral=True
        )
        
        def check(m):
            return m.author.id == interaction.user.id and m.channel == interaction.channel
        
        try:
            message = await self.cog.bot.wait_for('message', check=check, timeout=60.0)
            await self.process_user_removal(interaction, message.content)
            try:
                await rate_limiter.safe_delete(message)
            except discord.NotFound:
                pass
        except asyncio.TimeoutError:
            await interaction.followup.send("⏰ Temps écoulé.", ephemeral=True)
    
    async def transfer_ownership(self, interaction):
        await interaction.response.send_message(
            "👑 **Transfert de Propriété**\n\nMentionnez l'utilisateur ou donnez son ID pour transférer la propriété du canal:\n\n*Exemple: @NewOwner ou 123456789*\n\n⚠️ Cette action est irréversible !",
            ephemeral=True
        )
        
        def check(m):
            return m.author.id == interaction.user.id and m.channel == interaction.channel
        
        try:
            message = await self.cog.bot.wait_for('message', check=check, timeout=60.0)
            await self.transfer_ownership_process(interaction, message.content)
            try:
                await rate_limiter.safe_delete(message)
            except discord.NotFound:
                pass
        except asyncio.TimeoutError:
            await interaction.followup.send("⏰ Temps écoulé.", ephemeral=True)
    
    async def toggle_soundboards(self, interaction):
        async with aiosqlite.connect(self.cog.db_path) as db:
            async with db.execute(
                'SELECT soundboards_enabled FROM temp_channels WHERE channel_id = ?',
                (self.channel_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return
                current_state = bool(row[0])
            
            new_state = not current_state
            await db.execute(
                'UPDATE temp_channels SET soundboards_enabled = ? WHERE channel_id = ?',
                (new_state, self.channel_id)
            )
            await db.commit()
        
        channel = self.cog.bot.get_channel(self.channel_id)
        if channel:
            # Apply soundboard permissions to all non-owner members
            for member in channel.members:
                if member.id == self.owner_id:
                    continue
                overwrites = channel.overwrites_for(member)
                if new_state:
                    # Enabled: Set to None (neutral/default permission)
                    overwrites.use_soundboard = None
                else:
                    # Disabled: Explicitly deny
                    overwrites.use_soundboard = False
                await rate_limiter.safe_channel_edit(channel, overwrites={
                    **channel.overwrites,
                    member: overwrites
                })
        
        self.soundboards_enabled = new_state
        await interaction.response.send_message(
            f"🎵 Soundboards {'✅ activés' if new_state else '❌ désactivés'}.",
            ephemeral=True
        )
        await self.refresh_embed()
    
    async def toggle_auto_apply(self, interaction):
        # Toggle auto-apply setting
        new_auto_apply = not self.auto_apply_settings
        
        async with aiosqlite.connect(self.cog.db_path) as db:
            # Update current channel setting
            await db.execute(
                'UPDATE temp_channels SET auto_apply_settings = ? WHERE channel_id = ?',
                (new_auto_apply, self.channel_id)
            )
            
            # Update user default setting
            await db.execute(
                'INSERT OR REPLACE INTO user_settings (user_id, auto_apply_enabled) VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET auto_apply_enabled = ?',
                (self.owner_id, new_auto_apply, new_auto_apply)
            )
            await db.commit()
        
        self.auto_apply_settings = new_auto_apply
        
        if new_auto_apply:
            # If enabling auto-apply, apply current settings immediately
            await self.apply_current_settings_to_user()
            await interaction.response.send_message(
                "🔄 ✅ Auto-application activée ! Vos paramètres actuels ont été sauvegardés et seront appliqués automatiquement lors de la création de vos prochains canaux.",
                ephemeral=True
            )
        else:
            await interaction.response.send_message(
                "🔄 ❌ Auto-application désactivée. Vos prochains canaux utiliseront les paramètres par défaut.",
                ephemeral=True
            )
        
        await self.refresh_embed()
    
    async def apply_current_settings_to_user(self):
        """Save current channel settings to user defaults"""
        async with aiosqlite.connect(self.cog.db_path) as db:
            async with db.execute(
                'SELECT channel_type, soundboards_enabled, channel_name, member_limit FROM temp_channels WHERE channel_id = ?',
                (self.channel_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return
                channel_type, soundboards, channel_name, member_limit = row
            
            async with db.execute(
                'SELECT user_id FROM channel_whitelist WHERE channel_id = ?',
                (self.channel_id,)
            ) as cursor:
                whitelist = [str(row[0]) for row in await cursor.fetchall()]
            
            async with db.execute(
                'SELECT user_id FROM channel_blacklist WHERE channel_id = ?',
                (self.channel_id,)
            ) as cursor:
                blacklist = [str(row[0]) for row in await cursor.fetchall()]
            
            await db.execute(
                '''INSERT OR REPLACE INTO user_settings 
                   (user_id, channel_type, soundboards_enabled, whitelist_json, blacklist_json, default_channel_name, default_member_limit, auto_apply_enabled)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                (self.owner_id, channel_type, soundboards, json.dumps(whitelist), json.dumps(blacklist), channel_name, member_limit, True)
            )
            await db.commit()
    
    async def save_settings(self, interaction):
        try:
            async with aiosqlite.connect(self.cog.db_path) as db:
                async with db.execute(
                    'SELECT channel_type, soundboards_enabled, channel_name, member_limit FROM temp_channels WHERE channel_id = ?',
                    (self.channel_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    if not row:
                        await interaction.response.send_message("❌ Erreur lors de la sauvegarde.", ephemeral=True)
                        return
                    channel_type, soundboards, channel_name, member_limit = row
                
                async with db.execute(
                    'SELECT user_id FROM channel_whitelist WHERE channel_id = ?',
                    (self.channel_id,)
                ) as cursor:
                    whitelist = [str(row[0]) for row in await cursor.fetchall()]
                
                async with db.execute(
                    'SELECT user_id FROM channel_blacklist WHERE channel_id = ?',
                    (self.channel_id,)
                ) as cursor:
                    blacklist = [str(row[0]) for row in await cursor.fetchall()]
                
                await db.execute(
                    '''INSERT OR REPLACE INTO user_settings 
                       (user_id, channel_type, soundboards_enabled, whitelist_json, blacklist_json, default_channel_name, default_member_limit)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(user_id) DO UPDATE SET 
                       channel_type = ?, soundboards_enabled = ?, whitelist_json = ?, 
                       blacklist_json = ?, default_channel_name = ?, default_member_limit = ?''',
                    (self.owner_id, channel_type, soundboards, json.dumps(whitelist), json.dumps(blacklist), channel_name, member_limit,
                     channel_type, soundboards, json.dumps(whitelist), json.dumps(blacklist), channel_name, member_limit)
                )
                await db.commit()
            
            await interaction.response.send_message("💾 Paramètres sauvegardés avec succès !", ephemeral=True)
        except Exception as e:
            logging.error(f"Error saving settings: {e}")
            if not interaction.response.is_done():
                await interaction.response.send_message("❌ Erreur lors de la sauvegarde.", ephemeral=True)
            else:
                await interaction.followup.send("❌ Erreur lors de la sauvegarde.", ephemeral=True)
    
    async def load_settings(self, interaction):
        async with aiosqlite.connect(self.cog.db_path) as db:
            async with db.execute(
                'SELECT channel_type, soundboards_enabled, whitelist_json, blacklist_json, default_channel_name, default_member_limit FROM user_settings WHERE user_id = ?',
                (self.owner_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    await interaction.response.send_message("❌ Aucun paramètre sauvegardé trouvé.", ephemeral=True)
                    return
                
                channel_type, soundboards, whitelist_json, blacklist_json, saved_channel_name, saved_member_limit = row
            
            await db.execute(
                'UPDATE temp_channels SET channel_type = ?, soundboards_enabled = ?, channel_name = ?, member_limit = ? WHERE channel_id = ?',
                (channel_type, soundboards, saved_channel_name, saved_member_limit or 0, self.channel_id)
            )
            
            await db.execute('DELETE FROM channel_whitelist WHERE channel_id = ?', (self.channel_id,))
            await db.execute('DELETE FROM channel_blacklist WHERE channel_id = ?', (self.channel_id,))
            
            whitelist = json.loads(whitelist_json)
            blacklist = json.loads(blacklist_json)
            
            for user_id in whitelist:
                await db.execute(
                    'INSERT INTO channel_whitelist (channel_id, user_id) VALUES (?, ?)',
                    (self.channel_id, int(user_id))
                )
            
            for user_id in blacklist:
                await db.execute(
                    'INSERT INTO channel_blacklist (channel_id, user_id) VALUES (?, ?)',
                    (self.channel_id, int(user_id))
                )
            
            await db.commit()
        
        # Apply all settings to the channel
        channel = self.cog.bot.get_channel(self.channel_id)
        if channel:
            try:
                # Apply name
                if saved_channel_name:
                    await rate_limiter.safe_channel_edit(channel, name=saved_channel_name)
                
                # Apply member limit
                limit_value = saved_member_limit if saved_member_limit and saved_member_limit > 0 else None
                await rate_limiter.safe_channel_edit(channel, user_limit=limit_value)
                
            except discord.HTTPException:
                pass
        
        self.current_type = channel_type
        self.soundboards_enabled = soundboards
        self.channel_name = saved_channel_name
        self.member_limit = saved_member_limit or 0
        
        await self.apply_channel_type(channel_type)
        await self.apply_soundboard_permissions()
        await interaction.response.send_message("📋 Paramètres appliqués avec succès !", ephemeral=True)
        await self.refresh_embed()
    
    async def set_channel_type(self, interaction, channel_type):
        async with aiosqlite.connect(self.cog.db_path) as db:
            await db.execute(
                'UPDATE temp_channels SET channel_type = ? WHERE channel_id = ?',
                (channel_type, self.channel_id)
            )
            await db.commit()
        
        self.current_type = channel_type
        await self.apply_channel_type(channel_type)
        
        type_messages = {
            'open': "🌍 Canal configuré en mode **Ouvert** - Accessible à tous",
            'fermé': "🔒 Canal configuré en mode **Fermé** - Visible mais accès restreint",
            'privé': "🔴 Canal configuré en mode **Privé** - Invisible au public"
        }
        
        await interaction.response.send_message(type_messages[channel_type], ephemeral=True)
        await self.refresh_embed()
    
    async def apply_channel_type(self, channel_type):
        channel = self.cog.bot.get_channel(self.channel_id)
        if not channel:
            return
        
        async with aiosqlite.connect(self.cog.db_path) as db:
            async with db.execute(
                'SELECT user_id FROM channel_whitelist WHERE channel_id = ?',
                (self.channel_id,)
            ) as cursor:
                whitelist_ids = [row[0] for row in await cursor.fetchall()]
            
            async with db.execute(
                'SELECT user_id FROM channel_blacklist WHERE channel_id = ?',
                (self.channel_id,)
            ) as cursor:
                blacklist_ids = [row[0] for row in await cursor.fetchall()]
        
        guild = channel.guild
        owner = guild.get_member(self.owner_id)
        
        overwrites = {
            owner: discord.PermissionOverwrite(
                manage_channels=True,
                connect=True,
                view_channel=True,
                use_soundboard=True,
                move_members=True,
                mute_members=True,
                deafen_members=True
            )
        }
        
        if channel_type == 'open':
            overwrites[guild.default_role] = discord.PermissionOverwrite(
                connect=True,
                view_channel=True
            )
        elif channel_type == 'fermé':
            overwrites[guild.default_role] = discord.PermissionOverwrite(
                connect=False,
                view_channel=True
            )
        elif channel_type == 'privé':
            overwrites[guild.default_role] = discord.PermissionOverwrite(
                connect=False,
                view_channel=False
            )
        
        for user_id in whitelist_ids:
            member = guild.get_member(user_id)
            if member:
                overwrites[member] = discord.PermissionOverwrite(
                    connect=True,
                    view_channel=True
                )
        
        for user_id in blacklist_ids:
            member = guild.get_member(user_id)
            if member:
                overwrites[member] = discord.PermissionOverwrite(
                    connect=False,
                    view_channel=False
                )
                if member in channel.members:
                    try:
                        await rate_limiter.execute_request(
                            member.move_to(None),
                            route=f'PATCH /guilds/{guild.id}/members/{member.id}',
                            major_params={'guild_id': guild.id}
                        )
                    except discord.HTTPException:
                        pass
        
        await rate_limiter.safe_channel_edit(channel, overwrites=overwrites)
        await self.apply_soundboard_permissions()
    
    async def apply_soundboard_permissions(self):
        channel = self.cog.bot.get_channel(self.channel_id)
        if not channel:
            return
            
        # Apply soundboard permissions based on current setting
        for member in channel.members:
            if member.id == self.owner_id:
                continue
            overwrites = channel.overwrites_for(member)
            if self.soundboards_enabled:
                # Enabled: Set to None (neutral/default permission)
                overwrites.use_soundboard = None
            else:
                # Disabled: Explicitly deny
                overwrites.use_soundboard = False
            await rate_limiter.execute_request(
                channel.set_permissions(member, overwrite=overwrites),
                route=f'PUT /channels/{channel.id}/permissions/{member.id}',
                major_params={'channel_id': channel.id}
            )
    
    async def process_user_list(self, interaction, content, list_type):
        user_ids = []
        parts = content.split()
        
        for part in parts:
            if part.startswith('<@') and part.endswith('>'):
                user_id = part[2:-1]
                if user_id.startswith('!'):
                    user_id = user_id[1:]
                try:
                    user_ids.append(int(user_id))
                except ValueError:
                    continue
            else:
                try:
                    user_ids.append(int(part))
                except ValueError:
                    continue
        
        if not user_ids:
            await interaction.followup.send("❌ Aucun utilisateur valide trouvé.", ephemeral=True)
            return
        
        # Check for mutual exclusion and remove conflicts
        conflicting_users = []
        async with aiosqlite.connect(self.cog.db_path) as db:
            opposite_table = 'channel_blacklist' if list_type == 'whitelist' else 'channel_whitelist'
            
            for user_id in user_ids:
                # Check if user is in the opposite list
                async with db.execute(
                    f'SELECT 1 FROM {opposite_table} WHERE channel_id = ? AND user_id = ?',
                    (self.channel_id, user_id)
                ) as cursor:
                    if await cursor.fetchone():
                        # Remove from opposite list
                        await db.execute(
                            f'DELETE FROM {opposite_table} WHERE channel_id = ? AND user_id = ?',
                            (self.channel_id, user_id)
                        )
                        conflicting_users.append(user_id)
                
                # Add to requested list
                table = f'channel_{list_type}'
                await db.execute(
                    f'INSERT OR IGNORE INTO {table} (channel_id, user_id) VALUES (?, ?)',
                    (self.channel_id, user_id)
                )
            
            await db.commit()
        
        async with aiosqlite.connect(self.cog.db_path) as db:
            async with db.execute(
                'SELECT channel_type FROM temp_channels WHERE channel_id = ?',
                (self.channel_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    await self.apply_channel_type(row[0])
        
        list_names = {'whitelist': 'liste blanche', 'blacklist': 'liste noire'}
        opposite_names = {'whitelist': 'liste noire', 'blacklist': 'liste blanche'}
        
        response = f"✅ {len(user_ids)} utilisateur(s) ajouté(s) à la {list_names[list_type]}."
        if conflicting_users:
            response += f"\n⚠️ {len(conflicting_users)} utilisateur(s) retiré(s) de la {opposite_names[list_type]} pour éviter les conflits."
        
        await interaction.followup.send(response, ephemeral=True)
        await self.refresh_embed()
    
    async def process_user_removal(self, interaction, content):
        user_ids = []
        parts = content.split()
        
        for part in parts:
            if part.startswith('<@') and part.endswith('>'):
                user_id = part[2:-1]
                if user_id.startswith('!'):
                    user_id = user_id[1:]
                try:
                    user_ids.append(int(user_id))
                except ValueError:
                    continue
            else:
                try:
                    user_ids.append(int(part))
                except ValueError:
                    continue
        
        if not user_ids:
            await interaction.followup.send("❌ Aucun utilisateur valide trouvé.", ephemeral=True)
            return
        
        removed_count = 0
        async with aiosqlite.connect(self.cog.db_path) as db:
            for user_id in user_ids:
                # Remove from both lists
                whitelist_cursor = await db.execute(
                    'DELETE FROM channel_whitelist WHERE channel_id = ? AND user_id = ?',
                    (self.channel_id, user_id)
                )
                blacklist_cursor = await db.execute(
                    'DELETE FROM channel_blacklist WHERE channel_id = ? AND user_id = ?',
                    (self.channel_id, user_id)
                )
                
                if whitelist_cursor.rowcount > 0 or blacklist_cursor.rowcount > 0:
                    removed_count += 1
            
            await db.commit()
        
        # Reapply channel permissions
        async with aiosqlite.connect(self.cog.db_path) as db:
            async with db.execute(
                'SELECT channel_type FROM temp_channels WHERE channel_id = ?',
                (self.channel_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    await self.apply_channel_type(row[0])
        
        if removed_count > 0:
            await interaction.followup.send(f"✅ {removed_count} utilisateur(s) retiré(s) des listes.", ephemeral=True)
        else:
            await interaction.followup.send("ℹ️ Aucun utilisateur n'a été trouvé dans les listes.", ephemeral=True)
        
        await self.refresh_embed()
    
    async def transfer_ownership_process(self, interaction, content):
        user_id = None
        content = content.strip()
        
        if content.startswith('<@') and content.endswith('>'):
            user_id_str = content[2:-1]
            if user_id_str.startswith('!'):
                user_id_str = user_id_str[1:]
            try:
                user_id = int(user_id_str)
            except ValueError:
                pass
        else:
            try:
                user_id = int(content)
            except ValueError:
                pass
        
        if not user_id:
            await interaction.followup.send("❌ Utilisateur non valide.", ephemeral=True)
            return
        
        guild = interaction.guild
        new_owner = guild.get_member(user_id)
        if not new_owner:
            await interaction.followup.send("❌ Utilisateur introuvable sur le serveur.", ephemeral=True)
            return
        
        channel = self.cog.bot.get_channel(self.channel_id)
        if not channel:
            await interaction.followup.send("❌ Canal introuvable.", ephemeral=True)
            return
        
        success = await self.cog.transfer_ownership_to(channel, user_id, automatic=False)
        if success:
            await interaction.followup.send(f"👑 Propriété transférée avec succès à **{new_owner.display_name}** !", ephemeral=True)
        else:
            await interaction.followup.send("❌ Erreur lors du transfert de propriété.", ephemeral=True)
    
    async def refresh_embed(self):
        channel = self.cog.bot.get_channel(self.channel_id)
        if channel:
            # Update button styles before refreshing
            self.update_button_styles()
            await self.cog.send_control_embed(channel, self.owner_id)

class ClaimOwnershipView(discord.ui.View):
    def __init__(self, cog, channel_id):
        super().__init__(timeout=300)
        self.cog = cog
        self.channel_id = channel_id
        self.message = None  # Will store message reference
        self.claimed = False  # Track if ownership was claimed
    
    async def update_for_owner_return(self, owner):
        """Update the view when the original owner returns"""
        if self.claimed:
            return  # Already claimed by someone else
            
        embed = discord.Embed(
            title="🔄 Propriétaire de Retour",
            description=f"**{owner.display_name}** est revenu et a automatiquement récupéré la propriété de son canal !",
            color=0x00ff00
        )
        embed.add_field(
            name="ℹ️ Information",
            value="Le canal est maintenant sous contrôle de son propriétaire original.\nLa revendication n'est plus possible.",
            inline=False
        )
        
        # Disable the button
        for item in self.children:
            item.disabled = True
            item.label = "✅ Propriétaire Récupéré"
        
        # Update the message if we have a reference
        if self.message:
            try:
                await rate_limiter.safe_edit(self.message, embed=embed, view=self)
            except (discord.NotFound, discord.HTTPException):
                pass
        
        self.stop()
    
    @discord.ui.button(label="👑 Revendiquer la propriété", style=discord.ButtonStyle.primary)
    async def claim_ownership(self, interaction, button):
        # Check if already claimed to prevent race conditions
        if self.claimed:
            await interaction.response.send_message("❌ Ce canal a déjà été revendiqué.", ephemeral=True)
            return
            
        channel = self.cog.bot.get_channel(self.channel_id)
        if not channel:
            await interaction.response.send_message("❌ Canal introuvable.", ephemeral=True)
            return
        
        # Check if original owner is back in the channel
        async with aiosqlite.connect(self.cog.db_path) as db:
            async with db.execute(
                'SELECT original_owner_id FROM temp_channels WHERE channel_id = ?',
                (self.channel_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    await interaction.response.send_message("❌ Canal temporaire introuvable.", ephemeral=True)
                    return
                original_owner_id = row[0]
        
        # Check if original owner is in the channel
        if original_owner_id:
            original_owner = channel.guild.get_member(original_owner_id)
            if original_owner and original_owner in channel.members:
                await interaction.response.send_message("❌ Le propriétaire original est de retour dans le canal. Vous ne pouvez plus le revendiquer.", ephemeral=True)
                
                # Update the message to reflect owner return
                await self.update_for_owner_return(original_owner)
                return
        
        if interaction.user not in channel.members:
            await interaction.response.send_message("❌ Vous devez être dans le canal vocal pour le revendiquer.", ephemeral=True)
            return
        
        # Mark as claimed early to prevent race conditions
        self.claimed = True
        
        success = await self.cog.transfer_ownership_to(channel, interaction.user.id, automatic=False)
        if success:
            await interaction.response.send_message(f"🎉 **{interaction.user.display_name}** est maintenant propriétaire du canal !", ephemeral=True)
            
            # Send public message to channel
            embed = discord.Embed(
                title="👑 Nouveau Propriétaire",
                description=f"**{interaction.user.display_name}** a pris possession du canal !",
                color=0x00ff00
            )
            try:
                await rate_limiter.safe_send(channel, embed=embed)
            except discord.Forbidden:
                pass
            
            # Clean up claim system
            await self.cog.cleanup_claim_system(self.channel_id)
            self.stop()
        else:
            # Reset claimed status on failure
            self.claimed = False
            await interaction.response.send_message("❌ Erreur lors de la revendication de propriété.", ephemeral=True)

async def setup(bot):
    await bot.add_cog(TemporaryChannels(bot))
