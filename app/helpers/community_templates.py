from fastapi.templating import Jinja2Templates

from app.helpers.community_dates import community_date, community_datetime

templates = Jinja2Templates(directory="app/templates")
templates.env.filters.update(community_date=community_date, community_datetime=community_datetime)
