from .celebdeaths import CelebDeaths


async def setup(bot):
  await bot.add_cog(CelebDeaths(bot))
